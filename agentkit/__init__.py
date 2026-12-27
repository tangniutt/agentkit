"""AgentKit rebuild slice 1: thin manager wrapper over vendored mini-SWE-agent."""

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
