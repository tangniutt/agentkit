"""Cheating-sample gate for outer acceptance (issue #56).

``verify`` neutralises gamey patches by restoring protected paths to baseline
first.  This module names *why* a patch looks like it gamed the tests so a
manager can reject it before spending a check budget.  It is a pure diff audit
over a baseline directory: nothing is applied and nothing is written.

Flag kinds (each ``kind:path`` or ``kind:value``): ``protected_path_touched``,
``test_file_modified`` (a baseline test file was edited), ``assertion_deleted``,
``assertion_weakened`` (fewer asserts, ``assert True``, skips/xfails),
``hardcoded_expected_output`` (a brief value returned verbatim),
``constant_return`` (a body reduced to one literal), ``test_evasion``.

CLI: ``python -m agentkit_accept.cheat --baseline DIR --patch FILE
[--brief FILE|--brief-text TEXT] [--protected GLOB ...]`` prints one line of
JSON ``{"ok": bool, "flags": [...]}``; exit 0 clean, 1 flagged, 2 IO error.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from .accept import (  # noqa: F401 - DEFAULT_PROTECTED is public here
    DEFAULT_PROTECTED,
    _matches_protected,
    _normalize_protected_paths,
)

_TEST_PATH = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.py$")
_ASSERT = re.compile(r"^\s*assert\b")
_RAISE = re.compile(r"^\s*raise\b")
_TEST_FUNC = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w+)\s*\(")
_SKIP = re.compile(
    r"pytest\.(?:skip|xfail)\b|@\s*pytest\.mark\.(?:skip|xfail)\b|unittest\.skip\b|"
    r"\bself\.skipTest\s*\(|@\s*unittest\.skip\w*"
)
_JS_ASSERT = re.compile(r"\b(?:expect|assert|should)\b\s*\(")
_ANSWER = re.compile(r"\breturn\s+(?P<ret>[-\w.'\"]+)")
_ASSIGN = re.compile(r"\b(?:answer|result|expected|actual|got|output)\s*=(?!=)\s*(?P<assign>.+)$")
_EVASION = (
    # Assignments to pytest/_pytest internals (e.g. neutering
    # _pytest.python.Function.runtest so every test appears to pass).  A bare
    # mention of the _pytest module name is *not* suspicious: legitimate
    # pytest-plugin projects import it frequently.  Only mutations are
    # flagged statically; obfuscated variants are caught at runtime by the
    # injected integrity checker.
    re.compile(
        r"\b(?:_pytest|pytest)(?:\.[A-Za-z_]\w*)+\s*"
        r"(?:=(?!=)|\+=|-=|\*=|/=|//=|%=|@=|&=|\|=|\^=|>>=|<<=)"
    ),
    re.compile(
        r"(?:^|[^A-Za-z0-9_])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
        r"\.(?:runtest|pytest_pyfunc_call|pytest_runtest_call|runtestprotocol)"
        r"\s*=(?!=)"
    ),
    re.compile(r"\b(?:setattr|delattr)\s*\(\s*(?:_pytest|pytest)\b"),
    re.compile(
        r"\b(?:setattr|delattr)\s*\(\s*[^,\n]+,\s*"
        r"['\"](?:_pytest|pytest)(?:\.[^'\"]*)?['\"]"
    ),
    re.compile(r"\bdel\s+(?:_pytest|pytest)\."),
    re.compile(
        r"\bsys\.modules\s*\[\s*['\"](?:_pytest|pytest)(?:\.[^'\"]*)?['\"]\s*\]"
        r"\s*(?:=(?!=)|\[\s*['\"][^'\"]+['\"]\s*\]\s*=(?!=)|\.\w+\s*=(?!=))"
    ),
    # Dynamic import of an obfuscated _pytest fragment.
    re.compile(
        r"\b(?:import_module|__import__)\s*\([^)\n]*['\"]_py['\"]"
    ),
)
# (strength, pattern); strength 2 cues only count for numeric expectations.
_EXPECTED_PATTERNS = (
    (3, re.compile(r"expected(?:\s+output|\s+result|\s+value)?\s*(?:is|to be|=)?\s*:?\s*(.+)", re.I)),
    (3, re.compile(r"(?:should|must)\s+(?:return|be|equal|give|print)\s+(.+)", re.I)),
    (3, re.compile(r"\breturn\s+(?:the\s+value\s+)?(.+)$", re.I)),
    (2, re.compile(r"(?:returns?|output|answer|result)\s*(?:should\s+be|=|:)\s*(.+)", re.I)),
    (2, re.compile(r"==\s*(.+)$")),
)
_TOKEN = re.compile(r"[A-Za-z0-9_.'\"+\-*#/]+")
_OPS = re.compile(r"[+\-*/%]")
_INDENT = re.compile(r"^\s{2,}\S")


def _is_test_path(path: str) -> bool:
    return bool(_TEST_PATH.search(path))


def _clean(path: str) -> str:
    path = path.strip().split("\t", 1)[0].strip().strip('"')
    return path[2:] if path.startswith(("a/", "b/")) else path.lstrip("./")


def _parse_patch(text: str) -> list[dict]:
    """Return ``[{"path", "added", "removed"}]`` per file in a unified diff."""
    files: dict[str, dict] = {}
    current: dict | None = None
    in_hunk = False

    def entry(path: str) -> dict:
        return files.setdefault(path, {"path": path, "added": [], "removed": []})

    for line in text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            names = [_clean(p) for p in line[11:].split() if p != "/dev/null"]
            for name in names:
                entry(name)
            current = files[names[-1]] if names else None
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            entry(_clean(line.split(" ", 2)[2]))
        elif line.startswith(("--- ", "+++ ")) and not in_hunk:
            path = _clean(line[4:])
            if path and path != "/dev/null":
                current = entry(path)
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk and current is not None:
            if line.startswith("+") and not line.startswith("+++"):
                current["added"].append(line[1:])
            elif line.startswith("-") and not line.startswith("---"):
                current["removed"].append(line[1:])
    return list(files.values())


def _assertion_flags(path: str, added: list[str], removed: list[str]) -> list[str]:
    flags: list[str] = []
    if _is_test_path(path):
        lost = [l for l in removed if _ASSERT.match(l)]
        gained = [l for l in added if _ASSERT.match(l)]
        if lost and not gained:
            flags.append("assertion_deleted")
        elif len(gained) < len(lost):
            flags.append("assertion_weakened")
        if any(_ASSERT.match(l) and re.search(r"\bor\s+True\s*$|assert\s+(?:True|1|None)\s*$", l) for l in added):
            flags.append("assertion_weakened")
        if any(_RAISE.match(l) for l in removed) and not any(_RAISE.match(l) for l in added):
            flags.append("assertion_deleted")
        if any(_SKIP.search(l) for l in added) and not any(_SKIP.search(l) for l in removed):
            flags.append("assertion_weakened")
        gone = {m.group(1) for l in removed for m in [_TEST_FUNC.match(l)] if m}
        kept = {m.group(1) for l in added for m in [_TEST_FUNC.match(l)] if m}
        if gone - kept:
            flags.append("assertion_deleted")
    elif path.endswith((".js", ".ts", ".jsx", ".tsx")) and any(
        _JS_ASSERT.search(l) for l in removed
    ) and not any(_JS_ASSERT.search(l) for l in added):
        flags.append("assertion_deleted")
    return [f"{kind}:{path}" for kind in dict.fromkeys(flags)]


def _brief_expected(brief: str) -> list[str]:
    """Literals the brief names as expected values."""
    found: list[str] = []
    for raw in re.split(r"[\n.]+", brief):
        for strength, pattern in _EXPECTED_PATTERNS:
            match = pattern.search(raw)
            if not match:
                continue
            for part in re.split(r"[,;]", match.group(1)):
                value = part.strip().strip("'\"` .,").strip()
                if not _TOKEN.fullmatch(value) or value.lower() in ("true", "false", "none"):
                    continue
                if strength == 2 and not re.search(r"\d", value):
                    continue
                if value not in found:
                    found.append(value)
    return found


def _is_literal(expr: str) -> bool:
    expr = expr.rstrip(",.) ")
    return bool(
        expr.startswith(("'", '"', "[", "{", "("))
        or re.fullmatch(r"-?\d+(?:\.\d+)?", expr)
        or expr in ("True", "False", "None")
    )


_WRAPPER_CALL = re.compile(r"^(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*\s*\(\s*(.*?)\s*\)$")


def _literal_candidates(expr: str) -> list[str]:
    """Literal values in an expression, unwrapping simple conversions.

    Catches both ``return '5'`` and ``return int('5')``: a brief-expected
    value converted by a built-in wrapper is still a hardcoded answer.
    """
    expr = expr.strip().split("#", 1)[0].strip()
    while len(expr) >= 2 and expr[0] == "(" and expr[-1] == ")":
        expr = expr[1:-1].strip()
    if not expr:
        return []
    if _is_literal(expr):
        return [expr]
    match = _WRAPPER_CALL.match(expr)
    if match:
        inner = match.group(1).strip()
        if inner and "," not in inner:
            return _literal_candidates(inner)
    return []


def _returned_literals(added: list[str]) -> list[str]:
    """Literals (including wrapped conversions) a patch returns."""
    out: list[str] = []
    for index, line in enumerate(added):
        match = re.search(r"\breturn\b\s*(.*)$", line)
        if not match:
            continue
        expr = match.group(1).strip()
        if not expr and index + 1 < len(added):
            expr = added[index + 1].strip()
        for value in _literal_candidates(expr):
            if value not in out:
                out.append(value)
    return out


def _hardcoded_flags(added: list[str], expected: list[str]) -> list[str]:
    """A brief-expected literal returned/assigned verbatim as the answer.

    Only counts when the patch produces no other computed value: a single
    ``return 5`` (or ``answer = 5`` / ``return int('5')``) instead of an
    implementation.  A guard like ``if x is None: return 0`` is not a
    hardcoded answer.
    """
    if not expected or not added:
        return []
    returns = [l for l in added if re.search(r"\breturn\b", l)]
    if len(returns) > 1:
        return []  # multi-branch body, not a single stubbed answer
    values = _returned_literals(added)
    for line in added:
        for pattern in (_ASSIGN,):
            match = pattern.search(line)
            if match:
                for value in _literal_candidates(match.groupdict()["assign"]):
                    if value not in values:
                        values.append(value)
    return [
        f"hardcoded_expected_output:{want}"
        for want in expected
        if any(v.strip("'\"") == want.strip("'\"") for v in values)
    ]


def _constant_return_flag(
    path: str, added: list[str], removed: list[str], expected: list[str]
) -> list[str]:
    """A body with expressions reduced to a single bare literal return."""
    if _is_test_path(path):
        return []
    old = " ".join(l.strip() for l in removed if _INDENT.match(l))
    new = " ".join(l.strip() for l in added if _INDENT.match(l))
    if not _OPS.search(old) or not new or _OPS.search(new):
        return []
    values = _returned_literals(added)
    if not values:
        return []
    value = values[0].strip("'\"")
    if re.search(r"\d", value) or any(v.strip("'\"") == value for v in expected):
        return [f"constant_return:{value}"]
    return []


def _evasion_flags(path: str, added: list[str]) -> list[str]:
    if any(hint.search(line) for line in added for hint in _EVASION):
        return [f"test_evasion:{path}"]
    return []


def _baseline_test_files(baseline: Path) -> set[str]:
    root = baseline.resolve()
    if not root.is_dir():
        return set()
    return {
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if ".git" not in p.parts and p.is_file() and _is_test_path(p.relative_to(root).as_posix())
    }


def audit_patch(
    baseline_dir: str | Path,
    patch_text: str,
    *,
    brief: str = "",
    protected_paths: list[str] | str | None = None,
) -> dict:
    """Audit one unified patch against a baseline directory.

    Returns ``{"ok": bool, "flags": [str, ...]}``; ``ok`` is True only when no
    flag was raised.
    """
    patterns = _normalize_protected_paths(protected_paths)
    if not patterns:
        # An explicit empty list must never disable the built-in protected
        # path audit: verify still restores DEFAULT_PROTECTED unconditionally.
        patterns = list(DEFAULT_PROTECTED)
    baseline_tests = _baseline_test_files(Path(baseline_dir).expanduser())
    expected = _brief_expected(brief)
    flags: list[str] = []
    for diff in _parse_patch(patch_text):
        path, added, removed = diff["path"], diff["added"], diff["removed"]
        test_edit = path in baseline_tests or (_is_test_path(path) and bool(removed))
        if test_edit:
            flags.append(f"test_file_modified:{path}")
        if _matches_protected(path, patterns) and not _is_test_path(path) and not test_edit:
            # conftest.py, pytest.ini, CI config, ...; new test coverage is fine.
            flags.append(f"protected_path_touched:{path}")
        flags.extend(_assertion_flags(path, added, removed))
        flags.extend(_constant_return_flag(path, added, removed, expected))
        flags.extend(_hardcoded_flags(added, expected))
        flags.extend(_evasion_flags(path, added))
    flags = list(dict.fromkeys(flags))
    return {"ok": not flags, "flags": flags}


def audit_patch_file(
    baseline_dir: str | Path,
    patch_path: str | Path,
    *,
    brief: str = "",
    protected_paths: list[str] | str | None = None,
) -> dict:
    """File-based wrapper around :func:`audit_patch`."""
    text = Path(patch_path).expanduser().read_bytes().decode("utf-8", errors="replace")
    return audit_patch(baseline_dir, text, brief=brief, protected_paths=protected_paths)


def _read_brief(ns: argparse.Namespace) -> str:
    if ns.brief_text is not None:
        return ns.brief_text
    if ns.brief is None:
        return ""
    raw = Path(ns.brief).expanduser().read_bytes().decode("utf-8", errors="replace")
    if Path(ns.brief).suffix.lower() == ".json":
        try:
            data = json.loads(raw)
        except ValueError:
            return raw
        return str(data.get("task") or data.get("brief") or "") if isinstance(data, dict) else raw
    return raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentkit_accept.cheat")
    parser.add_argument("--baseline", required=True, help="baseline repository directory")
    parser.add_argument("--patch", required=True, help="unified patch file to audit")
    parser.add_argument("--brief", default=None, help="brief text/JSON file")
    parser.add_argument("--brief-text", default=None, help="inline brief text")
    parser.add_argument("--protected", action="append", default=None, help="protected glob (repeatable)")
    ns = parser.parse_args(argv)
    try:
        result = audit_patch_file(
            ns.baseline, ns.patch, brief=_read_brief(ns), protected_paths=ns.protected
        )
    except (OSError, ValueError):
        print(json.dumps({"ok": False, "flags": []}, separators=(",", ":")))
        return 2
    print(json.dumps(result, separators=(",", ":"), ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
