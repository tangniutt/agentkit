# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6 decision seat: one generic, optional decision-model client.

A "decision seat" asks a model a STRUCTURED question with named options and receives a
probability per option. Nothing here is provider-specific: the reference configuration is a
Gemini Decision 1 endpoint, but the seat is a plain JSON-over-HTTP call, so any endpoint that
speaks the same request shape can be configured instead. Stdlib ``urllib`` only.

Design rules (owner-approved, 2026-12-11):

* **Off by default.** ``[decision] enabled = false`` is the default; with the table absent or
  disabled this module never opens a socket and every seat keeps today's behaviour
  byte-for-byte. ``decision_settings`` returns ``enabled: False`` for any malformed table.
* **Advisory only.** A seat may record an opinion, escalate, or (only with an explicit opt-in
  AND a confidence at/above the threshold) recommend. It never accepts, never overrides the
  deterministic owner rules, never blocks a job, and never guesses: every failure path returns
  a labelled ``unavailable`` result with a reason and the caller degrades to today's behaviour.
* **Measured, not predicted.** A result carries the model id, the latency actually observed,
  the probabilities the endpoint returned and the threshold that was applied. Raw usage is
  passed through when the endpoint returns it; it is never synthesised.
* **Keys are names, never values.** ``[decision] key_env`` is the NAME of the environment
  variable holding the API key. The key is read from the environment at call time, sent only in
  an ``Authorization`` header (or a configured auth header), and never written to a result, a
  log, a record or a test. ``decision_settings`` reports ``key_env`` (a name) and ``key_present``
  (a boolean), never the value.

**Free-tier data warning (config comments and docs, not only code).** The reference endpoint's
free tier may use submitted content to improve its products. Configure a decision seat only for
PUBLIC project content; never send private repository content to a free tier. See the
``[decision]`` block in :data:`agentkit.config.EXAMPLE` and ``docs/platform-isolation.md``.

Transport is injectable: ``decide(..., transport=callable)`` receives ``(request: dict,
timeout_s: float, headers: dict) -> dict`` and returns the decoded JSON object. Tests pass a
fake; there is no network in the test suite.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

DEFAULTS = {
    "enabled": False,
    "endpoint": "",
    "model": "",
    # The NAME of the env var that holds the key; empty means "no key configured".
    "key_env": "",
    # Sent as the value of ``auth_header`` when a key is present.
    "auth_header": "Authorization",
    "auth_scheme": "Bearer",
    "timeout_s": 30.0,
    "confidence_threshold": 0.8,
    # Seats that act (never the officer pre-screen, which is record-only by definition).
    "explore_recommend_insert": False,
    "tool_rank_apply": False,
}

ACTIONS = ("record", "escalated", "recommended", "applied")
UNAVAILABLE = "unavailable"


def valid_action(value) -> bool:
    """True for a seat action label: one of :data:`ACTIONS` or :data:`UNAVAILABLE`."""
    return value in ACTIONS or value == UNAVAILABLE


def _num(value, default, *, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    v = float(value)
    if low is not None and v < low:
        return default
    if high is not None and v > high:
        return default
    return v


def decision_settings(cfg: dict) -> dict:
    """``[decision]`` in effect: defaults overridden by valid values. Never reads a key value.

    A malformed table (wrong type, bad value) keeps the default, so a config typo degrades to
    "disabled", never to a crash. ``key_present`` is computed here for diagnostics; the value
    never leaves the environment.
    """
    raw = (cfg or {}).get("decision")
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    for key in ("endpoint", "model", "key_env", "auth_header", "auth_scheme"):
        value = raw.get(key)
        if isinstance(value, str):
            out[key] = value.strip()
    for key in ("explore_recommend_insert", "tool_rank_apply"):
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    if isinstance(raw.get("enabled"), bool):
        out["enabled"] = raw["enabled"]
    out["timeout_s"] = _num(raw.get("timeout_s"), DEFAULTS["timeout_s"], low=0.0)
    out["confidence_threshold"] = _num(raw.get("confidence_threshold"),
                                       DEFAULTS["confidence_threshold"], low=0.0, high=1.0)
    # A table that names an endpoint but no model cannot answer; say so rather than guess.
    out["key_present"] = bool(out["key_env"] and os.environ.get(out["key_env"]))
    out["configured"] = bool(out["enabled"] and out["endpoint"] and out["model"])
    return out


def _question_spec(questions: dict) -> dict:
    """Normalise ``{name: {"type", "instructions", "criteria"}}`` into the request shape."""
    out = {}
    for name, q in (questions or {}).items():
        if not isinstance(q, dict):
            raise ValueError(f"question {name!r} must be an object")
        kind = str(q.get("type") or "").strip()
        if kind not in ("noul", "choice"):
            raise ValueError(f"question {name!r}: type must be 'noul' or 'choice'")
        criteria = q.get("criteria")
        if kind == "choice":
            if not isinstance(criteria, dict) or not criteria:
                raise ValueError(f"question {name!r}: a choice needs a non-empty criteria map")
            criteria = {str(k): str(v) for k, v in criteria.items()}
        else:
            criteria = {}
        out[str(name)] = {"type": kind,
                          "instructions": str(q.get("instructions") or ""),
                          "criteria": criteria}
    if not out:
        raise ValueError("at least one question is required")
    return out


def _headers(settings: dict) -> dict:
    headers = {"Content-Type": "application/json"}
    key = os.environ.get(settings.get("key_env") or "") if settings.get("key_env") else None
    if key:
        scheme = str(settings.get("auth_scheme") or "").strip()
        headers[settings.get("auth_header") or "Authorization"] = f"{scheme} {key}".strip()
    return headers


def _post(request: dict, timeout_s: float, headers: dict, endpoint: str) -> dict:
    """The default transport: one JSON POST. Any failure raises; ``decide`` labels it."""
    body = json.dumps(request).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - configured endpoint
        raw = resp.read().decode("utf-8", "replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("response is not a JSON object")
    return data


def _answer(data: dict, questions: dict) -> tuple:
    """``(answers, reason)``: probabilities per option, or a reason the answer is malformed.

    Accepted shapes (the reference endpoint's and a minimal one):
      ``{"answers": {name: {"probabilities": {option: p}}}}``
      ``{"answers": {name: {"options": [{"label": o, "probability": p}]}}}``
    A ``noul`` question may instead answer with free ``text`` (no option list); it contributes
    no confidence, so a seat that ACTS can never act on it. Anything else is ``malformed``: no
    answer is invented, and an answer that names an option outside the question's criteria is
    refused (the model does not define the option set)."""
    raw = data.get("answers")
    if not isinstance(raw, dict):
        return None, "no 'answers' object in the response"
    out = {}
    for name, q in questions.items():
        entry = raw.get(name)
        if not isinstance(entry, dict):
            return None, f"answer {name!r} missing"
        probs = entry.get("probabilities")
        if not isinstance(probs, dict) and q["type"] == "noul":
            # Reference endpoint shape (live-verified 2026-12-12): a noul answer is
            # {"type": "noul", "noul": p_yes, "confidence": p_yes} with no probabilities dict.
            p = entry.get("noul")
            if isinstance(p, (int, float)) and not isinstance(p, bool) and 0.0 <= float(p) <= 1.0:
                probs = {"yes": float(p), "no": 1.0 - float(p)}
        if not isinstance(probs, dict):
            opts = entry.get("options")
            probs = ({str(o.get("label")): o.get("probability") for o in opts
                      if isinstance(o, dict)} if isinstance(opts, list) else None)
        if not isinstance(probs, dict) or not probs:
            text = entry.get("text")
            if q["type"] == "noul" and isinstance(text, str):
                out[name] = {"text": text[:2000], "probabilities": {}, "top": None,
                             "confidence": None}
                continue
            return None, f"answer {name!r} carries no probabilities"
        clean = {}
        for option, p in probs.items():
            if isinstance(p, bool) or not isinstance(p, (int, float)):
                return None, f"answer {name!r}: probability for {option!r} is not a number"
            clean[str(option)] = float(p)
        if q["type"] == "choice" and not set(clean) <= set(q["criteria"]):
            extra = sorted(set(clean) - set(q["criteria"]))
            return None, f"answer {name!r} names unknown option(s) {extra[:3]}"
        top = max(clean, key=lambda k: (clean[k], k))
        out[name] = {"probabilities": clean, "top": top, "confidence": clean[top]}
    return out, ""


def unavailable(reason: str, settings: dict, *, action: str = UNAVAILABLE, latency_ms=None) -> dict:
    """A labelled ``unavailable`` result: what a seat returns when it could not answer."""
    return {"status": UNAVAILABLE, "reason": str(reason)[:240], "action": action,
            "preliminary": True, "model": settings.get("model") or None,
            "latency_ms": latency_ms, "answers": {}, "threshold": settings.get("confidence_threshold"),
            "raw_usage": None}


def decide(text: str, questions: dict, *, cfg: Optional[dict] = None, settings: Optional[dict] = None,
           transport: Optional[Callable] = None, clock: Optional[Callable] = None,
           env_key: Optional[str] = None) -> dict:
    """Ask one structured decision question. NEVER raises; any failure is a labelled result.

    Returns ``{"status": "answered"|"unavailable", "answers": {name: {probabilities, top,
    confidence}}, "model", "latency_ms", "threshold", "raw_usage", "action", "preliminary",
    "reason"?}``.

    ``action`` is what the caller may do with it: ``record`` (answer recorded, confidence at or
    above the threshold) or ``escalated`` (below threshold -- hand to the existing path with the
    probability that triggered it). A seat that opts in may rewrite it to ``recommended`` /
    ``applied`` after deciding. An ``unavailable`` result has ``action: "unavailable"`` and a
    ``reason``; the caller degrades to today's behaviour.

    ``transport`` is ``(request, timeout_s, headers) -> dict``; injectable for tests.
    ``clock`` is a monotonic callable (seconds); tests pass a fake to make latency exact.
    ``env_key`` overrides the key lookup (tests only; defaults to ``os.environ[key_env]``).
    """
    s = decision_settings(cfg) if settings is None else dict(settings)
    if not s.get("enabled"):
        return unavailable("decision seat disabled ([decision] enabled=false)", s)
    if not s.get("endpoint") or not s.get("model"):
        return unavailable("decision seat not configured ([decision] endpoint/model)", s)
    try:
        qspec = _question_spec(questions)
    except ValueError as exc:
        return unavailable(f"bad question: {exc}", s)
    key = env_key if env_key is not None else (
        os.environ.get(s.get("key_env") or "") if s.get("key_env") else None)
    if s.get("key_env") and not key:
        return unavailable(f"no API key in ${s['key_env']}", s)

    request = {"model": s["model"],
               "input": [{"type": "text", "text": str(text or "")}],
               "questions": qspec}
    headers = {"Content-Type": "application/json"}
    if key:
        scheme = str(s.get("auth_scheme") or "").strip()
        headers[s.get("auth_header") or "Authorization"] = f"{scheme} {key}".strip()
    call = transport or (lambda req, timeout_s, hdrs: _post(req, timeout_s, hdrs, s["endpoint"]))
    t0 = (clock or time.monotonic)()
    try:
        data = call(request, float(s["timeout_s"]), headers)
    except urllib.error.HTTPError as exc:
        return unavailable(f"HTTP {exc.code}", s, latency_ms=_ms(clock, t0))
    except Exception as exc:  # noqa: BLE001 - a seat must never raise into the caller
        return unavailable(f"{type(exc).__name__}: {str(exc)[:160]}", s, latency_ms=_ms(clock, t0))
    latency = _ms(clock, t0)
    if not isinstance(data, dict):
        return unavailable("response is not a JSON object", s, latency_ms=latency)
    answers, why = _answer(data, qspec)
    if answers is None:
        return unavailable(f"malformed answer: {why}", s, latency_ms=latency)
    threshold = float(s["confidence_threshold"])
    scored = [a["confidence"] for a in answers.values() if a.get("confidence") is not None]
    # No scored answer (a free-text noul only) can never clear the bar: it is recorded, but a
    # seat that acts must not act on it, so it is reported as escalated-to-the-existing-path.
    worst = min(scored) if scored else 0.0
    return {"status": "answered", "reason": "", "model": s["model"], "latency_ms": latency,
            "answers": answers, "threshold": threshold,
            "min_confidence": worst, "action": "record" if scored and worst >= threshold else "escalated",
            "preliminary": True, "raw_usage": data.get("usage") if isinstance(data.get("usage"), dict)
            else None}


def _ms(clock, t0) -> Optional[float]:
    try:
        return round(((clock or time.monotonic)() - t0) * 1000.0, 3)
    except Exception:  # noqa: BLE001 - latency is a measurement, never a reason to fail
        return None


def confident(result: Optional[dict], threshold: Optional[float] = None) -> bool:
    """True when the result is answered AND its weakest answer clears the threshold.

    A seat that wants to ACT (opt-in only) must gate on this; an ``unavailable`` result and a
    below-threshold answer are both False, so no seat ever acts on a low-confidence answer.
    """
    if not isinstance(result, dict) or result.get("status") != "answered":
        return False
    if result.get("min_confidence") is None:
        return False
    limit = float(result.get("threshold") if threshold is None else threshold)
    return float(result.get("min_confidence") or 0.0) >= limit


def labelled(result: Optional[dict]) -> dict:
    """The record a seat writes: always labelled preliminary, with what it actually measured.

    Never carries the API key, the request text or the raw response: model, latency, the
    probabilities for each question, the threshold and the action taken. ``unavailable`` keeps
    its reason so a reader knows the seat was consulted and could not answer.
    """
    r = result or {}
    out = {"preliminary": True, "status": r.get("status") or UNAVAILABLE,
           "model": r.get("model") or None, "threshold": r.get("threshold"),
           "action": r.get("action") if valid_action(r.get("action")) else UNAVAILABLE,
           "latency_ms": r.get("latency_ms")}
    if r.get("status") == "answered":
        out["answers"] = {name: {"probabilities": a.get("probabilities"),
                                 "top": a.get("top"), "confidence": a.get("confidence"),
                                 **({"text": a["text"]} if a.get("text") else {})}
                          for name, a in (r.get("answers") or {}).items()}
        out["min_confidence"] = r.get("min_confidence")
        if r.get("raw_usage"):
            out["raw_usage"] = r["raw_usage"]
    else:
        out["reason"] = r.get("reason") or "unavailable"
    return out
