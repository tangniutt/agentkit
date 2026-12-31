"""AgentKit rebuild slice 1: thin manager wrapper over vendored mini-SWE-agent."""

# Issues #73/#84: harden at the earliest Python-controlled moment.  Any
# process started with a credential in its environment (including short-lived
# CLI commands such as `run status`) or with a secret-fd option in argv
# (`--api-key-fd`, `--model-proxy-fd`) must not leave /proc/<pid>/environ,
# /proc/<pid>/fd or /proc/<pid>/mem readable to same-UID workers while the
# full CLI imports and before an inherited secret fd is read.
_SECRET_FD_FLAGS = ("--api-key-fd", "--model-proxy-fd")


def _argv_requests_secret_fd(argv=None) -> bool:
    """True when this process was started to receive a secret over an fd."""
    try:
        import sys as _sys

        args = _sys.argv if argv is None else argv
        prefixes = tuple(_flag + "=" for _flag in _SECRET_FD_FLAGS)
        for _arg in args:
            if isinstance(_arg, str) and (_arg in _SECRET_FD_FLAGS or _arg.startswith(prefixes)):
                return True
    except Exception:  # noqa: BLE001 - hardening must never break import
        return False
    return False


def _early_harden() -> None:
    try:
        import os as _os

        secret = _argv_requests_secret_fd()
        for _name, _value in _os.environ.items():
            if secret:
                break
            if not _value:
                continue
            # The holder proxy dummy / per-run caller token is a non-credential
            # capability, not the real API key: treating it as a secret would
            # make the keyless worker dumpable=0 and hide its environment.
            if _value == "agentkit-holder-dummy" or _value.startswith("agentkit-holder-"):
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
