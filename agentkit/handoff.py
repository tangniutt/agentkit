# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 5c: one worker-handoff schema (``handoff/v2``), one validator, one normaliser.

A worker's handoff exists today in four shapes: the seven-field completion report
(``report.structure``, in ``report.json["handover"]``), the resume-zone summary
(``report.handover``: files_changed/blockers), the retry snapshot facts (``snapshot.facts``) and
the model-switch ``protocol.HandoffPacket``. They stay as they are -- their consumers read them --
and :func:`normalize` maps any of them onto ONE versioned record:

``schema``           "handoff/v2"
``task``             task id or null
``verdict``          verifier verdict or null (never the worker's own claim)
``status``           worker/segment status, "unknown" when not known
``base``             base commit or null
``acceptance_sha256`` frozen acceptance hash or null
``changed_files``    list[str]
``commands_run``     list[{cmd, exit}] (exit int or null)
``checks``           list[{cmd?, result, ...}] verbatim from the verifier
``dead_ends``        list[str]
``open_questions``   list[str]
``next_step``        str
``source``           which shape it was read from: report | report_json | resume | snapshot | packet

:func:`validate` is strict (unknown keys and wrong types are refused); :func:`normalize` never
invents a value -- what the source does not hold is null / [] / "". Producers
(``tasks.verify_task`` -> ``report.json``, ``resumepack.retry_snapshot`` -> ``snapshot.json``)
add a ``handoff_v2`` key only when ``[tasks] handoff_v2 = true`` (default false), so with the flag
off every record is byte-identical to before.
"""

from __future__ import annotations

from . import report as R

SCHEMA = "handoff/v2"
KEYS = ("schema", "task", "verdict", "status", "base", "acceptance_sha256", "changed_files",
        "commands_run", "checks", "dead_ends", "open_questions", "next_step", "source")
SOURCES = ("report", "report_json", "resume", "snapshot", "packet")


def enabled(cfg: dict) -> bool:
    return ((cfg or {}).get("tasks") or {}).get("handoff_v2") is True


def _opt_str(v):
    return str(v) if isinstance(v, str) and v.strip() else None


def _kind(src: dict) -> str:
    if "from_backend" in src and "to_backend" in src:
        return "packet"
    if isinstance(src.get("handover"), dict):
        return "report_json"
    if isinstance(src.get("facts"), dict) or any(k in src for k in ("last_verdict", "failing_checks",
                                                                         "files_changed_total", "stopped_because")):
        return "snapshot"
    if "files_changed" in src or "blockers" in src:
        return "resume"
    return "report"


def normalize(src, *, task: dict | None = None) -> dict:
    """Any known handoff shape -> a valid handoff/v2 record. Never raises, never invents."""
    src = src if isinstance(src, dict) else {}
    t = task if isinstance(task, dict) else {}
    kind = _kind(src)
    ident = {"task": _opt_str(t.get("id")), "verdict": _opt_str(t.get("verdict")),
             "base": _opt_str(t.get("base")), "acceptance_sha256": _opt_str(t.get("acceptance_sha256"))}
    if kind == "packet":
        seven = R.structure(status=src.get("reason") or R.UNKNOWN, changed_files=src.get("changed_files"),
                            checks=src.get("checks"), open_questions=src.get("unknowns"))
        ident.update(task=_opt_str(src.get("task_id")) or ident["task"],
                     base=_opt_str(src.get("base_commit")) or ident["base"],
                     acceptance_sha256=_opt_str(src.get("acceptance_sha256")) or ident["acceptance_sha256"])
    elif kind == "report_json":
        seven = R.normalize(src["handover"])
        ident.update(task=_opt_str(src.get("task")) or ident["task"],
                     verdict=_opt_str(src.get("verdict")) or ident["verdict"],
                     acceptance_sha256=_opt_str(src.get("acceptance_sha256")) or ident["acceptance_sha256"])
    elif kind == "resume":
        seven = R.structure(status=src.get("status") or R.UNKNOWN, changed_files=src.get("files_changed"),
                            open_questions=src.get("blockers"), next_step=src.get("next_step") or "")
    elif kind == "snapshot":
        f = src.get("facts") if isinstance(src.get("facts"), dict) else src
        seven = R.structure(status=f.get("status") or R.UNKNOWN, changed_files=f.get("files_changed"),
                            checks=[{"cmd": c, "result": "fail"} for c in f.get("failing_checks") or []],
                            dead_ends=f.get("dead_ends"), next_step=f.get("next_step") or "")
        ident["verdict"] = _opt_str(f.get("last_verdict")) or ident["verdict"]
    else:
        seven = R.normalize(src)
        ident["verdict"] = _opt_str(src.get("verdict")) or ident["verdict"]
    vals = {"schema": SCHEMA, **ident, **{k: seven[k] for k in R.FIELDS}, "source": kind}
    return validate({k: vals[k] for k in KEYS})


def validate(value) -> dict:
    """The record as-is, or ValueError naming the first problem."""
    if not isinstance(value, dict):
        raise ValueError("a handoff/v2 record must be an object")
    extra = sorted(set(value) - set(KEYS))
    missing = [k for k in KEYS if k not in value]
    if extra or missing:
        raise ValueError(f"handoff/v2 keys: missing {missing}, unknown {extra}")
    if value["schema"] != SCHEMA:
        raise ValueError(f"unsupported handoff schema: {value['schema']!r}")
    if value["source"] not in SOURCES:
        raise ValueError(f"unknown handoff source: {value['source']!r}")
    for k in ("task", "verdict", "base", "acceptance_sha256"):
        if value[k] is not None and (not isinstance(value[k], str) or not value[k]):
            raise ValueError(f"{k} must be a non-empty string or null")
    R.validate({k: value[k] for k in R.FIELDS})
    return value


def is_valid(value) -> bool:
    try:
        validate(value)
        return True
    except (ValueError, KeyError, TypeError):
        return False
