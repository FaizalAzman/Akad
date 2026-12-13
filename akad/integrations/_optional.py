"""Import an optional library, or say how to install it."""
from __future__ import annotations

import importlib
from types import ModuleType


def missing_message(module: str, *, feature: str, install: str) -> str:
    """The :class:`ImportError` text for a missing optional *module*."""
    return f"{feature} needs the {module!r} module, which is not installed. {install}"


def import_optional(module: str, *, feature: str, install: str) -> ModuleType:
    """Import *module*; if it is missing, raise :class:`ImportError` naming
    *feature* (what needs it) and *install* (how to get it)."""
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise ImportError(missing_message(module, feature=feature, install=install)) from exc
