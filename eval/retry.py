"""Failure-retry classify/distill (ticket 01). Deterministic, no model.

Event dicts are loosely typed; the helpers below only look at a few keys:
``type``/``kind``/``event`` (str), ``round`` (int), ``edits`` (int),
``file(s)``/``path`` (str or list of str), ``error`` (str), ``infra`` (bool).
"""

from __future__ import annotations

import re

HARD_STOP_ROUNDS = 25
CAPSULE_CHAR_LIMIT = 1200
CHARS_PER_TOKEN = 4
TOP_FILES = 5

INFRA_TYPES = {
    "infra",
    "infra_error",
    "infra_failure",
    "rate_limit",
    "rate_limited",
    "network_error",
    "connection_error",
    "timeout",
    "sandbox_error",
}
EDIT_TYPES = {"edit", "write", "patch", "file_edit", "apply_patch", "create"}
DONE_TYPES = {"done", "finish", "finished", "complete", "completed", "task_done"}
ROUND_TYPES = {"round", "step", "turn", "attempt"}

_TEST_NAME_RE = re.compile(
    r"(^|/)(tests?|spec|__tests__)/"  # anything under a test directory
    r"|(^|/)test_[^/]*$"  # test_*.py
    r"|_test\.[a-z0-9]+$"  # *_test.py
    r"|::test",  # pytest node ids
    re.IGNORECASE,
)

DIRECTIVES = {
    "no_edit_hard_stop": (
        "Make a concrete file edit early instead of re-reading or re-running; "
        "stop exploring after a couple of rounds and change the source."
    ),
    "empty_patch": (
        "Produce a real patch: edit at least one source file before reporting done."
    ),
    None: "Infra failure: retry the task; do not count it as unresolved.",
}


def _kind(event):
    for key in ("type", "kind", "event", "name", "status"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _is_infra(event):
    if event.get("infra") is True:
        return True
    if _kind(event) in INFRA_TYPES:
        return True
    error = event.get("error")
    if isinstance(error, str) and "infra" in error.lower():
        return True
    return False


def _edit_count(events):
    total = 0
    for event in events:
        if _kind(event) in EDIT_TYPES:
            total += 1
            continue
        total += max(0, _int(event.get("edits")))
    return total


def _round_count(events):
    counted = 0
    max_round = 0
    for event in events:
        if _kind(event) in ROUND_TYPES:
            counted += 1
        max_round = max(max_round, _int(event.get("round")))
    return max(counted, max_round)


def classify(events):
    """Return 'no_edit_hard_stop'|'empty_patch'|None from task events list of dicts."""
    events = [e for e in (events or []) if isinstance(e, dict)]
    if any(_is_infra(e) for e in events):
        return None
    if _edit_count(events):
        return None
    if _round_count(events) >= HARD_STOP_ROUNDS:
        return "no_edit_hard_stop"
    if any(_kind(e) in DONE_TYPES for e in events):
        return "empty_patch"
    return None


def _is_test_name(name):
    return bool(_TEST_NAME_RE.search(str(name)))


def _event_files(event):
    raw = []
    for key in ("files", "file", "paths", "path"):
        value = event.get(key)
        if isinstance(value, str):
            raw.append(value)
        elif isinstance(value, (list, tuple)):
            raw.extend(v for v in value if isinstance(v, str))
    return raw


def _top_files(events):
    counts = {}
    for event in events:
        for name in _event_files(event):
            if _is_test_name(name):
                continue
            counts[name] = counts.get(name, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [name for name, _ in ordered[:TOP_FILES]]


def _capsule(cls, rounds, edits, files, directive, budget):
    lines = [
        "trigger: %s" % (cls or "infra"),
        "rounds: %d" % rounds,
        "edits: %d" % edits,
        "top_files: %s" % (", ".join(files) if files else "none"),
        "directive: %s" % directive,
    ]
    text = "\n".join(lines)
    if len(text) <= budget:
        return text
    # Shrink the file list first, then hard-truncate.
    kept = list(files)
    while kept:
        kept.pop()
        lines[3] = "top_files: %s" % (", ".join(kept) if kept else "none")
        text = "\n".join(lines)
        if len(text) <= budget:
            return text
    return text[:budget]


def distill(events, max_tokens=300):
    """Return <=max_tokens capsule string: trigger, rounds, edits, top files, directive."""
    try:
        tokens = int(max_tokens)
    except (TypeError, ValueError):
        tokens = 300
    budget = min(CAPSULE_CHAR_LIMIT, max(0, tokens) * CHARS_PER_TOKEN)
    if budget <= 0:
        return ""
    events = [e for e in (events or []) if isinstance(e, dict)]
    cls = classify(events)
    return _capsule(
        cls,
        _round_count(events),
        _edit_count(events),
        _top_files(events),
        DIRECTIVES[cls],
        budget,
    )


def census(records):
    """Count unresolved by class; return dict."""
    counts = {"no_edit_hard_stop": 0, "empty_patch": 0}
    for record in records or []:
        if isinstance(record, dict):
            if "events" in record:
                cls = classify(record.get("events"))
            else:
                cls = record.get("class", record.get("classification"))
        else:
            cls = classify(record)
        if cls in counts:
            counts[cls] += 1
    return counts
