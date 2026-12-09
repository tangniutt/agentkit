# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-24: optional decision model - a small local OpenAI-compatible endpoint in ADVISORY seats.

The feature ships OFF. When it is off, unconfigured, slow, broken or unsure, :func:`advise`
returns ``None`` and the caller runs exactly the flow it ran before C-24. A seat may reorder,
annotate or narrow a candidate list; it may never drop an item, change a verdict, or gate
acceptance / merges / safety checks.

Every outcome is one redacted event (``decision`` with ``outcome=engaged`` or ``fallback`` and a
stable ``reason``) on the caller's run log, so an acceptance exam can count engagements against
fallbacks with ``agentkit logs RUN``.

One attempt, no retries: a decision model that needs two attempts to answer inside a 2 s budget
is not an accelerator. Inputs are redacted with :func:`redact.redact` and the same texts the
existing paths already handle; nothing else leaves the process.
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

from .config import decision_settings
from .redact import redact_text
from .secretscan import scan as _secret_scan

# Seats (the contract's advisory-only v1 list). A seat name is an event field, not a code path.
SEATS = ("curator_triage", "pack_prefilter", "dispatch_lint")

MAX_INPUT_CHARS = 24000        # bounded prompt; the seats clip their own evidence well below this
MAX_OUTPUT_TOKENS = 256        # advice is a small JSON object, never prose
MAX_RESPONSE_BYTES = 1 << 20

FALLBACK_REASONS = ("disabled", "unconfigured", "timeout", "http_error", "transport_error",
                    "unparsable", "low_confidence")


@dataclass
class Advice:
    """A parsed, confident piece of advice plus the bookkeeping tests and events need."""

    seat: str
    data: dict
    confidence: float
    latency: float

    def get(self, key, default=None):
        return self.data.get(key, default)


@dataclass
class Outcome:
    """What the last call did, published for the acceptance exam and for tests (never user-facing)."""

    engaged: int = 0
    fallback: int = 0
    by_reason: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)      # [(seat, outcome, reason, confidence, latency)]

    def record(self, seat: str, outcome: str, reason: Optional[str], confidence: Optional[float],
               latency: float) -> None:
        self.calls.append((seat, outcome, reason, confidence, round(latency, 3)))
        if outcome == "engaged":
            self.engaged += 1
        else:
            self.fallback += 1
            self.by_reason[reason or "unknown"] = self.by_reason.get(reason or "unknown", 0) + 1

    def summary(self) -> dict:
        return {"engaged": self.engaged, "fallback": self.fallback, "by_reason": dict(self.by_reason)}


STATS = Outcome()
# Seats install a callback to attach the decision events to their own log (task id / CLI run id).
# Set to None to test the client without any log. Seats set this for the duration of one call.
EVENT_SINK: Optional[Callable[[dict], None]] = None


def reset_stats() -> None:
    global STATS
    STATS = Outcome()


def _emit(seat: str, outcome: str, reason: Optional[str], confidence: Optional[float], latency: float,
          detail: Optional[dict] = None) -> None:
    # This function is the ONLY place a call outcome reaches the counter and the log. It must not
    # raise (the client's outer guard would hide a broken sink), and a seat must never see one.
    try:
        STATS.record(seat, outcome, reason, confidence, latency)
        sink = EVENT_SINK
        if sink is None:
            return
        rec = {"event": "decision", "seat": seat, "outcome": outcome,
               "latency": round(latency, 3)}
        if reason:
            rec["reason"] = reason
        if confidence is not None:
            rec["confidence"] = round(confidence, 3)
        if detail:
            rec.update(detail)
        sink(rec)
    except Exception:
        pass


# ---------------------------------------------------------------- parsing


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_CONF_KEYS = ("confidence", "score", "certainty")


def parse_advice(text: str) -> Optional[dict]:
    """The first JSON object in a model reply, or None. Never raises on arbitrary text."""
    s = str(text or "").strip()
    if not s:
        return None
    s = _FENCE_RE.sub("", s).strip()
    try:
        doc = json.loads(s)
    except ValueError:
        i, j = s.find("{"), s.rfind("}")
        if i < 0 or j <= i:
            return None
        try:
            doc = json.loads(s[i:j + 1])
        except ValueError:
            return None
    return doc if isinstance(doc, dict) else None


def confidence_of(doc: dict) -> Optional[float]:
    """The reply's own confidence, clamped to [0, 1]; None when it does not state one."""
    if not isinstance(doc, dict):
        return None
    for key in _CONF_KEYS:
        value = doc.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return max(0.0, min(1.0, float(value)))
    return None


def _clip(value, n: int) -> str:
    s = str(value or "")
    return s if len(s) <= n else s[:n] + "…"


# ---------------------------------------------------------------- the call


def _post(endpoint: str, payload: dict, timeout: float) -> dict:
    """One POST to ``<endpoint>/chat/completions``; raises OSError subclasses on transport trouble."""
    url = endpoint.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    # A loopback decision model is local by construction: never route it through an HTTP proxy.
    opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}))
              if host in ("127.0.0.1", "localhost", "::1") else urllib.request.build_opener())
    with opener.open(req, timeout=timeout) as r:
        raw = r.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("response too large")
    return json.loads(raw.decode("utf-8", "replace"))


def advise(ctx, seat: str, prompt: str, *, cfg: Optional[dict] = None,
           stats: Optional[Outcome] = None) -> Optional[Advice]:
    """Ask the decision model for advisory output for ``seat``; None means "run the original flow".

    Returns None on ANY of: not enabled, not configured, timeout, HTTP/transport error, unparsable
    output, or confidence below ``min_confidence``. Never raises into caller code: every failure
    is a fallback event and a None return.
    """
    started = time.monotonic()
    st = stats if stats is not None else STATS
    try:
        conf = decision_settings((cfg if cfg is not None else getattr(ctx, "config", None)) or {})
        if not conf["enabled"]:
            return _fallback(seat, "disabled", started, st)
        if not conf["configured"]:
            return _fallback(seat, "unconfigured", started, st)
        body = _clip(prompt, MAX_INPUT_CHARS)
        if not body.strip():
            return _fallback(seat, "unparsable", started, st)
        # Contract invariant 4: the same redaction + secret scan the existing paths use, applied
        # before anything leaves the process. A masked hit is still sent, but never the secret.
        body = _secret_scan(redact_text(body))[0]
        payload = {"model": conf["model"] or "decision", "temperature": 0,
                   "max_tokens": MAX_OUTPUT_TOKENS,
                   "messages": [{"role": "user", "content": body}]}
        try:
            resp = _post(conf["endpoint"], payload, conf["timeout_seconds"])
        except (socket.timeout, TimeoutError):
            return _fallback(seat, "timeout", started, st)
        except urllib.error.HTTPError:
            return _fallback(seat, "http_error", started, st)
        except urllib.error.URLError as e:
            reason = "timeout" if isinstance(e.reason, (socket.timeout, TimeoutError)) else "transport_error"
            return _fallback(seat, reason, started, st)
        except (OSError, ValueError):
            return _fallback(seat, "transport_error", started, st)
        try:
            text = resp["choices"][0]["message"].get("content")
        except (KeyError, IndexError, TypeError, AttributeError):
            return _fallback(seat, "unparsable", started, st)
        doc = parse_advice(str(text or ""))
        if doc is None:
            return _fallback(seat, "unparsable", started, st)
        confidence = confidence_of(doc)
        if confidence is None or confidence < conf["min_confidence"]:
            return _fallback(seat, "low_confidence", started, st, confidence=confidence)
        latency = time.monotonic() - started
        _emit(seat, "engaged", None, confidence, latency)
        return Advice(seat=seat, data=doc, confidence=confidence, latency=latency)
    except Exception:      # template/client bugs are fallbacks too; a seat never sees an exception
        _fallback(seat, "transport_error", started, st)
        return None


def _fallback(seat: str, reason: str, started: float, st: Outcome,
              confidence: Optional[float] = None) -> None:
    _emit(seat, "fallback", reason, confidence, time.monotonic() - started)
    return None


def seat_call(ctx, seat: str, prompt: str, *, cfg: Optional[dict] = None) -> Optional[Advice]:
    """The only entry point seats use: gate, one call, an event on the caller's run log.

    "Off" (``enabled = false``) is the shipped state, not a fallback: no call, no event, no cost.
    As soon as the feature is enabled, every outcome is measurable: an engaged call, a timeout, an
    HTTP/transport error, an unparsable reply, low confidence, or "enabled but no endpoint" all
    become one ``decision`` event (``outcome=engaged|fallback`` + ``reason``) on ``ctx.run_id``'s
    log, which ``agentkit logs RUN`` replays. ``cfg`` overrides ``ctx.config``. Never raises.
    """
    from .config import decision_settings

    try:
        if not decision_settings(cfg if cfg is not None else (getattr(ctx, "config", None) or {}))["enabled"]:
            return None
    except Exception:
        return None
    global EVENT_SINK
    previous = EVENT_SINK
    try:
        from pathlib import Path

        from .events import EventLog

        log = EventLog(Path(ctx.root), getattr(ctx, "run_id", None) or "decision", "decision")

        def sink(rec: dict) -> None:
            fields = {k: v for k, v in rec.items() if k != "event"}
            log.emit("decision", **fields)

        EVENT_SINK = sink
        return advise(ctx, seat, prompt, cfg=cfg)
    except Exception:
        return None
    finally:
        EVENT_SINK = previous


# ---------------------------------------------------------------- seat helpers
#
# Each helper takes already-validated, already-redacted text (the seats own their evidence
# builders) and answers in one small JSON shape. They return None whenever the model does not
# engage - the caller must treat None as "do nothing", and tests sabotage that assumption.


def triage_prompt(proposals: list) -> str:
    """Ask for per-action priority scores. Every index must come back; the seat never drops one."""
    items = [{"i": i, "op": a.get("op"), "id": a.get("id"), "title": _clip(a.get("title") or a.get("reason"), 200),
              "body": _clip(a.get("body"), 400)} for i, a in enumerate(proposals)]
    return ("You triage memory-curator proposals for a coding agent. Score each action 0-1 by how much it "
            "helps future tasks (rejected options and corrections score higher than restatements). Do not "
            "drop or rewrite anything: score only.\n"
            'Return ONLY {"scores": [{"i": <index>, "score": <0-1>, "why": "<12 words>"}], '
            '"confidence": <0-1>}.\n'
            "Actions:\n" + json.dumps(items, ensure_ascii=False))


def prefilter_prompt(goal: str, candidates: list) -> str:
    """Ask which candidate ids are worth ranking. The seat keeps RRF's order over the survivors."""
    items = [{"id": m.get("id"), "title": _clip(m.get("title"), 120), "body": _clip(m.get("body"), 240)}
             for m in candidates]
    return ("A coding task is about to start. From the project-memory candidates below, name the ids that could "
            "plausibly help this task. Naming fewer is fine; never invent an id.\n"
            'Return ONLY {"keep": ["<id>", ...], "confidence": <0-1>}.\n'
            f"Task goal:\n{_clip(goal, 2000)}\n\nCandidates:\n" + json.dumps(items, ensure_ascii=False))


def lint_prompt(goal: str, goal_text: str, lint: list) -> str:
    """Ask for advisory hints about a brief. Hints are appended; the verdict never changes."""
    return ("Review this task brief for a coding worker. The deterministic linter already reported the listed "
            "warnings; add at most 2 short ADVISORY hints it missed (scope, hidden dependency, ambiguity). "
            "Never restate a listed warning, never pass or fail the brief.\n"
            'Return ONLY {"hints": ["<short hint>", ...], "confidence": <0-1>}.\n'
            f"Brief:\n{_clip(goal, 4000)}\n\nFull text:\n{_clip(goal_text, 8000)}\n\n"
            "Linter warnings:\n" + json.dumps(lint, ensure_ascii=False))


def _tuple_ints(raw) -> list:
    out = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            i, score = item.get("i"), item.get("score")
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            i, score = item[0], item[1]
        else:
            continue
        if isinstance(i, int) and not isinstance(i, bool) and isinstance(score, (int, float)) \
                and not isinstance(score, bool):
            out.append((i, max(0.0, min(1.0, float(score)))))
    return out


def seat_curator_scores(advice: Optional[Advice], count: int) -> Optional[list]:
    """[(index, score)] for a triage reply, or None. Out-of-range indices are ignored, never fatal."""
    if advice is None:
        return None
    rows = [(i, s) for i, s in _tuple_ints(advice.get("scores")) if 0 <= i < count]
    return rows or None


def seat_pack_keep(advice: Optional[Advice], candidates: list) -> Optional[list]:
    """The narrowed candidate list a prefilter reply asks for, or None. Unknown ids are ignored;
    an empty or non-narrowing answer is treated as no advice (the full list stays)."""
    if advice is None:
        return None
    keep = advice.get("keep")
    if not isinstance(keep, list):
        return None
    wanted = {str(x) for x in keep if isinstance(x, str)}
    narrowed = [m for m in candidates if m.get("id") in wanted]
    if not narrowed or len(narrowed) >= len(candidates):
        return None
    return narrowed


def seat_lint_hints(advice: Optional[Advice], limit: int = 2) -> Optional[list]:
    """Up to ``limit`` non-empty hint strings, prefixed for the report, or None."""
    if advice is None:
        return None
    raw = advice.get("hints")
    out = []
    for h in raw if isinstance(raw, list) else []:
        if isinstance(h, str) and h.strip():
            out.append("HINT: " + _clip(" ".join(h.split()), 200))
        if len(out) >= limit:
            break
    return out or None


__all__ = ["advise", "seat_call", "Advice", "Outcome", "STATS", "EVENT_SINK", "reset_stats",
           "parse_advice", "confidence_of", "triage_prompt", "prefilter_prompt", "lint_prompt",
           "seat_curator_scores", "seat_pack_keep", "seat_lint_hints", "SEATS", "FALLBACK_REASONS"]
