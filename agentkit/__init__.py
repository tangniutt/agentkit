"""AgentKit rebuild slice 1: thin manager wrapper over vendored mini-SWE-agent."""

# Issue #73: harden at the earliest Python-controlled moment.  Any process
# started with a credential in its environment (including short-lived CLI
# commands such as `run status`) must not leave /proc/<pid>/environ or
# /proc/<pid>/mem readable to same-UID workers while the full CLI imports.
def _early_harden() -> None:
    try:
        import os as _os

        secret = False
        for _name, _value in _os.environ.items():
            if not _value:
                continue
            _upper = _name.upper()
            if _upper in ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL"):
                secret = True
                break
            if _upper.endswith(
                ("_API_KEY", "_ACCESS_KEY", "_MASTER_KEY", "_SECRET_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
            ):
                secret = True
                break
            if _upper in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") and "@" in _value:
                secret = True
                break
            _low = _value.lower()
            if _upper == "AGENTKIT_API_BASE" and (
                "@" in _value.split("://", 1)[-1].split("/", 1)[0]
                or any(
                    token in _low
                    for token in (
                        "api_key=",
                        "api-key=",
                        "apikey=",
                        "token=",
                        "secret=",
                        "password=",
                        "passwd=",
                    )
                )
            ):
                secret = True
                break
        if secret:
            import ctypes as _ctypes

            _ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0)
    except Exception:  # noqa: BLE001 - hardening must never break import
        pass


_early_harden()

import importlib.metadata
import re
from pathlib import Path


def _version_from_pyproject() -> str:
    """Best-effort fallback for an uninstalled source tree."""
    try:
        text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    except OSError:
        return "0+unknown"
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    return match.group(1) if match else "0+unknown"


try:
    # Installed package metadata remains the source of truth.
    __version__ = importlib.metadata.version("agentkit")
except Exception:  # noqa: BLE001 - import must not crash on an uninstalled tree
    __version__ = _version_from_pyproject()
