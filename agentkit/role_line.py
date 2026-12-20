# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Manager-written one-line role, frozen against the task contract.

Workers never self-describe.  The manager writes a short verb + scope line at
dispatch time; a hash binds it to the frozen acceptance contract so changing
either side invalidates the identity.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .core import AKError

MAX_CHARS = 120
VERBS = ("修复", "实现", "审查", "验证", "重构", "补充", "定位", "fix", "implement", "review",
         "verify", "refactor", "add", "update", "audit")
_SELF = re.compile(r"(?i)^\s*(?:我是|工人|worker|agent|i\s+am)\b")


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def lint(text: str) -> list[str]:
    """Return actionable problems; an empty list means the line is dispatchable."""
    value = str(text or "").strip()
    if not value:
        return ["role_line is empty"]
    if len(value) > MAX_CHARS:
        return [f"role_line is {len(value)} chars; cap is {MAX_CHARS}"]
    if _SELF.match(value):
        return ["role_line must be a manager-written verb + scope, not self-description"]
    lowered = value.lower()
    if not any(lowered.startswith(v) for v in VERBS):
        return ["role_line must start with a verb (e.g. fix / 修复)"]
    if not re.search(r"[：:]|\s", value):
        return ["role_line needs a scope after ':' or '：'"]
    scope = re.split(r"[：:]|\s", value, maxsplit=1)
    if len(scope) < 2 or not scope[1].strip():
        return ["role_line needs a non-empty scope"]
    return []


def contract_hash(contract: Any) -> str:
    return hashlib.sha256(canonical(contract).encode("utf-8")).hexdigest()


def role_hash(text: str, contract: Any) -> str:
    errors = lint(text)
    if errors:
        raise AKError("role_line lint failed", "; ".join(errors), "manager must write a short verb + scope", code="AK-DASHBOARD")
    return hashlib.sha256(canonical({"role_line": str(text).strip(), "contract": contract_hash(contract)}).encode("utf-8")).hexdigest()


def freeze(text: str, contract: Any) -> dict:
    return {"role_line": str(text).strip(), "role_hash": role_hash(text, contract),
            "contract_sha256": contract_hash(contract)}


def verify(record: dict, contract: Any) -> bool:
    if not isinstance(record, dict) or not record.get("role_line"):
        return False
    expected = role_hash(record["role_line"], contract)
    return str(record.get("role_hash") or "") == expected and str(record.get("contract_sha256") or "") == contract_hash(contract)
