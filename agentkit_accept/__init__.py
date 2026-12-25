"""Public entry point for the agentkit outer acceptance package."""

from .accept import verify

__all__ = ["verify", "audit_patch", "audit_patch_file"]


def __getattr__(name: str):
    """Lazily expose the cheating-sample gate without importing it for ``-m``."""
    if name in ("audit_patch", "audit_patch_file"):
        from . import cheat

        return getattr(cheat, name)
    raise AttributeError(name)
