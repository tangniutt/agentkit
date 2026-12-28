"""Manager-side inbox: list/ack escalation cards and shadow-check patrols.

Escalation cards live at ``<runs_dir>/inbox/<run_id>.json`` (or ``--inbox DIR``)
and are written by the duty supervisor from template-built codes and paths
only.  This module never copies worker free text: ``list`` projects exactly
the manager contract fields ``run_id``, ``kind``, ``reason``, ``paths`` and
``recommended_next``.

Idempotency: ``ack`` removes the card file (mark + remove) and is always a
success, including for a missing card.  ``shadow`` compares a patrol file's
run ids against the inbox/drain set so a terminal run can never vanish
silently.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

from . import supervisor as duty
from .store import EnvError, RunStore, read_json, redact_value

CARD_FIELDS = ("run_id", "kind", "reason", "paths", "recommended_next")


def inbox_dir_for(store: RunStore, inbox: str | Path | None = None) -> Path:
    if inbox:
        return Path(inbox).expanduser().resolve()
    return (store.runs_dir / duty.INBOX_DIRNAME).resolve()


def _card_path(inbox_dir: Path, run_id: str) -> Path:
    return inbox_dir / f"{run_id}.json"


def _card_view(run_id: str, card: dict, runs_dir: Path | str | None = None) -> dict:
    """Template-built projection: codes and paths only, never free text."""
    paths = card.get("paths")
    if isinstance(paths, dict):
        paths = {str(k): str(v) for k, v in paths.items() if isinstance(v, str)}
    else:
        paths = {}
    reason = card.get("reason")
    if reason is not None and not isinstance(reason, str):
        reason = str(reason)
    kind = card.get("kind")
    if not isinstance(kind, str) or not kind:
        kind = duty.TERMINAL_KIND
    recommended = card.get("recommended_next")
    if not isinstance(recommended, str) or not recommended:
        recommended = duty._next_command(run_id, runs_dir)
    values = {
        "run_id": run_id,
        "kind": kind,
        "reason": reason,
        "paths": paths,
        "recommended_next": recommended,
    }
    # Contract-fixed projection fields only, in contract order.
    return {key: values[key] for key in CARD_FIELDS}


def list_cards(store: RunStore, inbox: str | Path | None = None) -> tuple[dict, int]:
    inbox_dir = inbox_dir_for(store, inbox)
    cards: list[dict] = []
    if inbox_dir.is_dir():
        for path in sorted(inbox_dir.iterdir(), key=lambda p: p.name):
            if not path.is_file() or path.is_symlink() or path.suffix != ".json":
                continue
            card = read_json(path)
            if not isinstance(card, dict):
                continue
            card = redact_value(card)
            run_id = card.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                run_id = path.stem
            cards.append(_card_view(run_id, card, store.runs_dir))
    return {"cards": cards, "count": len(cards)}, 0


def _safe_card_path(inbox_dir: Path, run_id: str) -> Path | None:
    """Resolve <inbox>/<run_id>.json only when it stays inside the inbox dir."""
    if not isinstance(run_id, str) or not run_id:
        return None
    if "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        return None
    if run_id.startswith("."):
        return None
    path = _card_path(inbox_dir, run_id)
    try:
        if path.resolve().parent != inbox_dir.resolve():
            return None
    except OSError:
        return None
    return path


def ack_card(
    store: RunStore, run_id: str, inbox: str | Path | None = None
) -> tuple[dict, int]:
    """Mark/remove the card for ``run_id``.  Idempotent: missing card is ok."""
    inbox_dir = inbox_dir_for(store, inbox)
    path = _safe_card_path(inbox_dir, run_id)
    existed = bool(path) and path.is_file() and not path.is_symlink()
    if existed:
        try:
            path.unlink()
        except FileNotFoundError:
            existed = False
    return {
        "acked": bool(existed),
        "run_id": run_id,
        "action": "ack" if existed else "noop",
        "next": "agentkit inbox list --runs-dir "
        + shlex.quote(str(store.runs_dir)),
    }, 0


def _terminal_runs_in_dir(store: RunStore) -> set[str]:
    """Run ids whose status.json is terminal (the drain-eligible set)."""
    out: set[str] = set()
    if not store.runs_dir.is_dir():
        return out
    ignored = {"worktrees", duty.QUEUE_DIRNAME, duty.INBOX_DIRNAME, duty.GROUPS_DIRNAME}
    for entry in store.runs_dir.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        if entry.name in ignored or entry.name.startswith("."):
            continue
        status = read_json(entry / "status.json")
        if isinstance(status, dict) and status.get("state") in ("done", "failed"):
            out.add(entry.name)
    return out


def _drain_set(store: RunStore, inbox_dir: Path) -> set[str]:
    """Run ids already surfaced: cards in inbox plus supervisor-drained runs.

    A drained run has a terminal journal event and a non-null ``acked_id`` in
    its ``supervisor-state.json`` (its terminal event is acknowledged, so it
    is accounted for by the drain path even when no card was needed).
    """
    drained: set[str] = set()
    if inbox_dir.is_dir():
        for path in inbox_dir.iterdir():
            if path.is_file() and not path.is_symlink() and path.suffix == ".json":
                card = read_json(path)
                run_id = card.get("run_id") if isinstance(card, dict) else None
                if isinstance(run_id, str) and run_id:
                    drained.add(run_id)
                else:
                    drained.add(path.stem)
    for run_id in _terminal_runs_in_dir(store):
        state = duty.read_state(store.run_dir(run_id))
        if state.get("acked_id"):
            drained.add(run_id)
    return drained


def _patrol_run_ids(patrol_file: Path) -> list[str]:
    """Extract run ids from a patrol file in any of the common shapes.

    Accepted: JSON list of ids/objects, JSON object with a list under
    ``runs``/``run_ids``/``entries``/``terminal``, JSONL lines, or plain text
    lines (path-like values contribute their obvious run id component).
    """
    try:
        raw_bytes = patrol_file.read_bytes()
    except OSError as e:
        raise EnvError(
            f"cannot read patrol file {patrol_file}: {e.strerror or e}",
            reason="env_error",
        ) from e
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise EnvError(
            f"cannot parse patrol file {patrol_file}: invalid UTF-8",
            reason="env_error",
        ) from e
    text = raw.strip()
    if not text:
        return []

    def _from_obj(obj) -> list[str]:
        found: list[str] = []
        if isinstance(obj, str):
            rid = _run_id_from_string(obj)
            if rid:
                found.append(rid)
        elif isinstance(obj, dict):
            rid = obj.get("run_id")
            if isinstance(rid, str) and rid:
                found.append(rid)
            for key, value in obj.items():
                if key == "run_id":
                    continue
                if isinstance(value, (list, dict)):
                    found.extend(_from_obj(value))
        elif isinstance(obj, list):
            for item in obj:
                found.extend(_from_obj(item))
        return found

    # A patrol file may be JSON, JSONL, or plain whitespace/text lines.  A
    # malformed whole-JSON document (including deeply nested or truncated JSON)
    # raises a one-line env error rather than silently treating braces as run
    # ids.  Valid JSONL remains supported: every nonempty line must parse.
    json_looking = text.startswith(("{", "["))
    try:
        parsed = json.loads(text)
    except (ValueError, UnicodeError, RecursionError) as e:
        parsed = None
        if json_looking:
            jsonl_items: list[object] = []
            jsonl_ok = True
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(lines) > 1:
                for line in lines:
                    try:
                        jsonl_items.append(json.loads(line))
                    except (ValueError, UnicodeError, RecursionError):
                        jsonl_ok = False
                        break
            else:
                jsonl_ok = False
            if jsonl_ok:
                try:
                    found: list[str] = []
                    for item in jsonl_items:
                        found.extend(_from_obj(item))
                    return _dedupe(found)
                except RecursionError as rec:
                    raise EnvError(
                        f"cannot parse patrol file {patrol_file}: JSON nesting too deep",
                        reason="env_error",
                    ) from rec
            raise EnvError(
                f"cannot parse patrol file {patrol_file}: malformed JSON "
                f"({type(e).__name__})",
                reason="env_error",
            ) from e
    if parsed is not None:
        try:
            return _dedupe(_from_obj(parsed))
        except RecursionError as e:
            raise EnvError(
                f"cannot parse patrol file {patrol_file}: JSON nesting too deep",
                reason="env_error",
            ) from e

    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            item = line
        try:
            out.extend(_from_obj(item))
        except RecursionError as e:
            raise EnvError(
                f"cannot parse patrol file {patrol_file}: JSON nesting too deep",
                reason="env_error",
            ) from e
    return _dedupe(out)


_RUN_FILE_NAMES = {
    "status.json",
    "result.json",
    "brief.json",
    "patch.diff",
    "events.jsonl",
    "trajectory.json",
    "worker.log",
    "supervisor-state.json",
    "verdict.json",
    "worker.log",
}


def _run_id_from_string(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    # Path-like entries: <runs_dir>/<run_id>/status.json or inbox/<run_id>.json
    if "/" in value or "\\" in value:
        parts = [p for p in value.replace("\\", "/").split("/") if p and p != "."]
        if not parts:
            return None
        tail = parts[-1]
        if tail in _RUN_FILE_NAMES and len(parts) >= 2:
            return parts[-2]
        if tail.endswith(".json"):
            return tail[:-5]
        if "." in tail and len(parts) >= 2:
            # e.g. .../<run_id>/patch.diff or <run_id>.txt
            stem = tail.rsplit(".", 1)[0]
            if stem in _RUN_FILE_NAMES or stem in ("patch", "status", "result"):
                return parts[-2]
            return parts[-2]
        return tail
    return value


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def shadow(
    store: RunStore, patrol_file: str | Path, inbox: str | Path | None = None
) -> tuple[dict, int]:
    """Report patrol run ids absent from the inbox/drain set.

    Exit 0 when nothing is missing (shadow agrees with the inbox), else 1.
    """
    inbox_dir = inbox_dir_for(store, inbox)
    patrol_ids = _patrol_run_ids(Path(patrol_file).expanduser())
    accounted = _drain_set(store, inbox_dir)
    missing = [rid for rid in patrol_ids if rid not in accounted]
    out = {
        "missing": missing,
        "count": len(missing),
        "patrol_count": len(patrol_ids),
        "next": "agentkit supervise --once --runs-dir " + shlex.quote(str(store.runs_dir)),
    }
    return out, (1 if missing else 0)
