# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP4: the one completion-report structure, defined once and read by every consumer.

A worker's result used to be free text (a 500-char ``claim``) plus a free-form ``report.json``.
That is not a handover: the next session, the duty officer and the manager each had to guess what
was there. This module fixes the shape, once:

``status``          str    required, non-empty. One of STATUSES when the producer knows it; a free
                           string is kept verbatim rather than guessed at (never invented).
``changed_files``   list[str]  required (may be empty). Repo-relative paths.
``commands_run``    list[{cmd, exit}]  required (may be empty). Every entry carries an exit code;
                           a command that never ran (timeout) is ``exit: null`` -- an explicit
                           "no exit code", never a guessed 0.
``checks``          list[dict]  required (may be empty). The verifier's checks, verbatim.
``dead_ends``       list[str]  optional (default []). Approaches that were tried and failed.
``open_questions``  list[str]  optional (default []). What the producer could not settle.
``next_step``       str    optional (default ""). What the next session should do first.
``raw``             str    optional. The verbatim producer text behind this structure, kept so a
                           parse that could not fill a field loses nothing (see ``parse``).

Empty-value rules: a missing (optional) field is ``[]`` / ``""``, never a made-up entry. A required
field that cannot be produced degrades to ``[]`` / ``"unknown"`` and ``degraded`` says which ones.
``raw`` is the only field that may hold unparsed prose; no structured field is ever filled with
guessed content.

Three consumers, one definition (no second copy anywhere):
  * ``tasks.verify_task`` writes it into ``report.json`` under the key ``handover``. The duty
    officer and the manager read exactly: ``<repo>/.agentkit/tasks/<task-id>/report.json`` ->
    ``["handover"]`` -> the seven keys. ``agentkit task report <id> --details`` prints the same
    block; the short view carries it trimmed (see next bullet). No officer code change is needed
    for this WP: the officer already reads that file; ``handover`` is a new key beside the old
    ones, so existing readers are unaffected.
  * ``tasks.compact_report`` renders it inside ``REPORT_CHARS`` for ``agentkit task report``,
    trimmed (a field is shortened) but never dropped;
  * WP6 feeds it into a downstream task as the resume zone: ``resumepack.render(report.handover(rep))``
    carries status/files/next_step/blockers forward today; ``commands_run`` and ``checks`` are
    not rendered by ``render`` and WP6 must read them from ``report.json`` when it builds the
    downstream brief (``test_resume_zone_can_carry_the_structure_forward`` pins both facts).

Parsing rules (``parse``), in order, each independently:
  1. JSON: a fenced ```json block, or the whole text if it is a JSON object. Known keys are taken.
  2. Labeled lines: ``status: ...`` / ``changed_files: a, b`` / ``next_step: ...`` and a
     ``commands_run`` list whose ``cmd -> exit N`` entries are read from either ``exit N``,
     ``exit_code: N`` or a trailing ``-> N``.
  3. The builtin worker: for ``commands_run`` the transcript is authoritative (every ``run`` tool
     call and its exit code), so a worker that never typed a command table still yields one.
  4. Anything not captured stays in ``raw``. ``degraded`` lists the required fields that had to be
     filled with an empty value / ``"unknown"``.
"""

from __future__ import annotations

import json
import re
from typing import Optional

FIELDS = ("status", "changed_files", "commands_run", "checks", "dead_ends", "open_questions",
          "next_step")
OPTIONAL = ("dead_ends", "open_questions", "next_step")
# Slice 4 (C-26 WP6) transport keys: a preset's structured deliverable rides INSIDE the seven-field
# report rather than as an eighth field of it. ``normalize`` drops unknown keys, so the group reads
# them from the raw report; these helpers name the two shapes once.
TRANSPORT = ("evidence_pack", "findings")
# Producer-known statuses. An unknown-but-present string is kept, not coerced.
STATUSES = ("done", "pass", "fail", "needs_review", "invalid", "stopped", "paused", "failed",
            "interrupted", "cancelled", "submitted", "unknown")
UNKNOWN = "unknown"

_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
_LABEL = re.compile(r"^\s*[-*]?\s*(status|changed_files|commands_run|checks|dead_ends|open_questions|next_step)"
                    r"\s*[:=]\s*(.*)$", re.I)
_CMD = re.compile(r"^\s*[-*]\s*(?:cmd\s*[:=]\s*)?(.+?)\s*(?:->|=>|→|exit(?:_code)?\s*[:=]?|\|)\s*(-?\d+)\s*$", re.I)
# A line that *states* "there are none" is parsed as an empty value, not as an item literally
# named "none". This is a fixed sentinel list, not a guess about unlabelled prose.
_NONE_WORDS = {"none", "(none)", "n/a", "na", "nothing", "no blockers", "no dead ends", "no questions", "-"}


def _sentinel(value: str) -> bool:
    return " ".join(str(value).strip().lower().split()) in _NONE_WORDS


# ---------------------------------------------------------------- types + validation


def _str_list(value, what: str) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value] if value.strip() else []
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{what} must be a list of strings, got {type(value).__name__}")
    out = []
    for item in value:
        if isinstance(item, dict):
            # tolerate {"path": ...} / {"cmd": ...} shapes without inventing anything
            item = item.get("path") or item.get("cmd") or item.get("file") or ""
        out.append(str(item).strip())
    return [x for x in out if x]


def _commands(value) -> list:
    """[{cmd, exit}]: the exit code is required by shape but may be None (never ran)."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("commands_run must be a list")
    out = []
    for item in value:
        if isinstance(item, str):
            m = _CMD.match(item)
            cmd, code = (m.group(1), int(m.group(2))) if m else (item, None)
            out.append({"cmd": str(cmd).strip(), "exit": code})
            continue
        if not isinstance(item, dict):
            raise ValueError("each commands_run entry must be an object with cmd and exit")
        cmd = str(item.get("cmd") or item.get("command") or "").strip()
        if not cmd:
            raise ValueError("each commands_run entry needs a cmd")
        code = item.get("exit", item.get("exit_code"))
        if code is not None:
            if isinstance(code, bool) or not isinstance(code, int):
                raise ValueError(f"exit must be an integer or null, got {code!r}")
        out.append({"cmd": cmd, "exit": code})
    return out


def structure(status: str = UNKNOWN, changed_files=None, commands_run=None, checks=None,
              dead_ends=None, open_questions=None, next_step: str = "", raw: Optional[str] = None,
              degraded=None) -> dict:
    """The canonical dict. Exactly the seven fields, every one always present.

    ``raw`` and ``degraded`` are bookkeeping *about* the structure, not fields of it; they are
    top-level siblings so a consumer can iterate ``FIELDS`` and see all seven every time."""
    out = {
        "status": str(status or UNKNOWN).strip() or UNKNOWN,
        "changed_files": _str_list(changed_files, "changed_files"),
        "commands_run": _commands(commands_run),
        "checks": [dict(c) if isinstance(c, dict) else {"result": str(c)}
                   for c in (checks if isinstance(checks, (list, tuple)) else []) if c],
        "dead_ends": _str_list(dead_ends, "dead_ends"),
        "open_questions": _str_list(open_questions, "open_questions"),
        "next_step": str(next_step or "").strip(),
    }
    if raw is not None:
        text = str(raw)
        if text.strip():
            out["raw"] = text
    degraded = [x for x in (degraded or []) if x in FIELDS]
    if degraded:
        out["degraded"] = sorted(set(degraded))
    return out


def validate(value: dict) -> dict:
    """True shape or ValueError. Reused by the writer and by every reader that distrusts a file."""
    if not isinstance(value, dict):
        raise ValueError("a completion report must be an object")
    missing = [f for f in FIELDS if f not in value]
    if missing:
        raise ValueError(f"missing field(s): {', '.join(missing)}")
    if not isinstance(value["status"], str) or not value["status"].strip():
        raise ValueError("status must be a non-empty string")
    if not isinstance(value["changed_files"], list) or any(not isinstance(x, str) for x in value["changed_files"]):
        raise ValueError("changed_files must be a list of strings")
    if not isinstance(value["commands_run"], list):
        raise ValueError("commands_run must be a list")
    for item in value["commands_run"]:
        if not isinstance(item, dict) or not isinstance(item.get("cmd"), str) or not item["cmd"].strip():
            raise ValueError("each commands_run entry needs a cmd")
        code = item.get("exit")
        if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
            raise ValueError("each commands_run entry's exit must be an integer or null")
    if not isinstance(value["checks"], list) or any(not isinstance(x, dict) for x in value["checks"]):
        raise ValueError("checks must be a list of objects")
    for key in ("dead_ends", "open_questions"):
        if not isinstance(value[key], list) or any(not isinstance(x, str) for x in value[key]):
            raise ValueError(f"{key} must be a list of strings")
    if not isinstance(value["next_step"], str):
        raise ValueError("next_step must be a string")
    return value


def is_valid(value) -> bool:
    try:
        validate(value)
        return True
    except (ValueError, KeyError, TypeError):
        return False


def normalize(value: dict) -> dict:
    """Read any dict that should be a structure: valid as-is, else coerce; never raises."""
    try:
        return validate(dict(value))
    except (ValueError, KeyError, TypeError):
        try:
            return structure(
                status=(value or {}).get("status") if isinstance(value, dict) else UNKNOWN,
                changed_files=(value or {}).get("changed_files"),
                commands_run=(value or {}).get("commands_run"),
                checks=(value or {}).get("checks"),
                dead_ends=(value or {}).get("dead_ends"),
                open_questions=(value or {}).get("open_questions"),
                next_step=(value or {}).get("next_step") or "",
                raw=(value or {}).get("raw") if isinstance(value, dict) else None,
                degraded=[f for f in FIELDS if not (isinstance(value, dict) and f in value)])
        except (ValueError, TypeError):
            return structure(raw=str(value)[:2000])


# ---------------------------------------------------------------- parse: free text -> structure


def _from_json(text: str) -> Optional[dict]:
    block = _JSON_FENCE.search(text)
    candidates = [block.group(1)] if block else []
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    for body in candidates:
        try:
            data = json.loads(body)
        except ValueError:
            continue
        if isinstance(data, dict) and any(k in data for k in FIELDS):
            return data
    return None


def _from_labels(text: str) -> dict:
    found: dict = {}
    current = None
    for line in text.splitlines():
        m = _LABEL.match(line)
        if m:
            current = m.group(1).lower()
            value = m.group(2).strip()
            if current in ("changed_files", "dead_ends", "open_questions"):
                items = [] if _sentinel(value) else [x.strip() for x in re.split(r"[,;]", value) if x.strip()]
                found.setdefault(current, []).extend(items)
            elif current == "commands_run":
                found.setdefault(current, [])
                if value:
                    cm = _CMD.match(value) or _CMD.match("- " + value)
                    found[current].append({"cmd": (cm.group(1) if cm else value).strip(),
                                           "exit": int(cm.group(2)) if cm else None})
            elif current == "next_step":
                found[current] = "" if _sentinel(value) else (value if not found.get(current)
                                                              else found[current] + " " + value)
            else:
                found[current] = value
            continue
        if current == "commands_run" and re.match(r"^\s*[-*]\s+\S", line):
            cm = _CMD.match(line)
            if cm:
                found.setdefault(current, []).append({"cmd": cm.group(1).strip(), "exit": int(cm.group(2))})
        elif current in ("changed_files", "dead_ends", "open_questions") and re.match(r"^\s*[-*]\s+\S", line):
            item = line.lstrip().lstrip("-*").strip()
            if item:
                found.setdefault(current, []).append(item)
    return found


def parse(text: str, *, transcript_commands=None) -> dict:
    """Free text -> structure. Never invents a field; whatever is not parsed stays in ``raw``.

    ``transcript_commands`` is the builtin worker's authoritative ``[{cmd, exit}]`` from the
    transcript; it fills ``commands_run`` when the text did not, without overriding the text."""
    text = str(text or "")
    data = _from_json(text) or _from_labels(text)
    degraded = []
    if not data.get("status"):
        degraded.append("status")
    status = str(data.get("status") or "").strip()
    if not status:
        status = UNKNOWN
    commands = []
    try:
        commands = _commands(data.get("commands_run"))
    except ValueError:
        degraded.append("commands_run")
    if not commands and transcript_commands:
        commands = _commands(transcript_commands)
    if not commands:
        degraded.append("commands_run")
    for key in ("changed_files", "dead_ends", "open_questions"):
        if not data.get(key):
            degraded.append(key)
    raw = text.strip()
    # raw is redundant when the text *was* the structure (JSON) and nothing was lost; keep it otherwise
    keep_raw = raw if not (data and _from_json(text) and not degraded) else None
    return structure(status=status, changed_files=data.get("changed_files"), commands_run=commands,
                     checks=data.get("checks"), dead_ends=data.get("dead_ends"),
                     open_questions=data.get("open_questions"), next_step=data.get("next_step") or "",
                     raw=keep_raw, degraded=degraded)


# ---------------------------------------------------------------- compact rendering


def _clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    if n <= 0:
        return ""
    return text if len(text) <= n else text[: max(0, n - 1)] + "…"


def _checks(checks: list, n: int, chars: int) -> list:
    """Compact check rows: identity (result/exit) plus a clipped failure reason; no log ids."""
    out = []
    for c in checks[: max(0, n)]:
        if not isinstance(c, dict):
            out.append({"result": str(c)[:chars]})
            continue
        row = {"result": c.get("result")}
        if c.get("exit") is not None:
            row["exit"] = c["exit"]
        if c.get("result") != "pass" and c.get("why"):
            row["why"] = _clip(c.get("why"), chars)
        out.append(row)
    return out


# Renderings tried in order: the first one that fits the measured room is used. Every step keeps
# all seven keys; only list lengths and string lengths shrink. (0, 0) is the floor: bare keys.
STEPS = ((3, 80, 60), (2, 60, 50), (1, 40, 36), (1, 24, 24), (0, 0, 0))


def compact(value: dict, *, items: int = 3, item_chars: int = 80, cmd_chars: int = 60) -> dict:
    """A trimmed structure: all seven keys survive, each may be shorter. Never drops a key."""
    v = normalize(value)
    out = {
        "status": v["status"],
        "changed_files": [_clip(p, item_chars) for p in v["changed_files"][:items]],
        "commands_run": [{"cmd": _clip(c["cmd"], cmd_chars), "exit": c["exit"]}
                         for c in v["commands_run"][:items]],
        "checks": _checks(v["checks"], items, item_chars),
        "dead_ends": [_clip(x, item_chars) for x in v["dead_ends"][:items]],
        "open_questions": [_clip(x, item_chars) for x in v["open_questions"][:items]],
        "next_step": _clip(v["next_step"], item_chars),
    }
    for key in ("changed_files", "commands_run", "checks", "dead_ends", "open_questions"):
        more = len(v[key]) - len(out[key])
        if more > 0:
            out[f"{key}_more"] = more
    if "degraded" in v:
        out["degraded"] = v["degraded"]
    return out


def fits(value: dict, room: int, size=len) -> dict:
    """The largest rendering of ``value`` that fits ``room`` characters (``size`` measures it).

    The last step always fits because it holds the seven keys with empty values; if the measured
    room cannot even hold that (a pathological caller), the bare-key form is still returned
    rather than dropping a field -- a caller that cannot afford seven short keys has a budget
    bug, and losing a hard constraint silently would be worse than overshooting."""
    for items, item_chars, cmd_chars in STEPS:
        cand = compact(value, items=items, item_chars=item_chars, cmd_chars=cmd_chars)
        if size(cand) <= room:
            return cand
    return compact(value, items=0, item_chars=0, cmd_chars=0)


def parse_transport(text: str) -> dict:
    """Read the transport payloads a producer embedded in its free text (a fenced ```json block).

    Same JSON reader ``parse`` uses; only :data:`TRANSPORT` keys are returned. A producer that
    typed none yields ``{}`` -- nothing is inferred from prose."""
    data = _from_json(str(text or ""))
    return transport(data if isinstance(data, dict) else {})


def transport(value: dict) -> dict:
    """The preset deliverables a producer may attach beside the seven fields (never inside).

    ``evidence_pack`` (an explore preset's structured facts) and ``findings`` (a review preset's
    advisory list) are not fields of the completion report: they are payloads carried in the same
    JSON object. This returns only the ones present and well-enough shaped to route; a malformed
    payload is dropped rather than repaired (the caller records the loss)."""
    out = {}
    if not isinstance(value, dict):
        return out
    if isinstance(value.get("evidence_pack"), dict):
        out["evidence_pack"] = value["evidence_pack"]
    if isinstance(value.get("findings"), list):
        out["findings"] = [str(x)[:400] for x in value["findings"] if str(x).strip()]
    return out


def handover(value: dict) -> dict:
    """The shape the resume zone carries (``resumepack.render``). Same seven fields, plus status."""
    v = normalize(value)
    return {"files_changed": v["changed_files"], "next_step": v["next_step"],
            "blockers": v["open_questions"] + v["dead_ends"], "status": v["status"]}
