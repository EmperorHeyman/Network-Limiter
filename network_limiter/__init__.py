"""network_limiter — per-process network bandwidth limiter for Windows.

Public API
----------
- :class:`NetworkLimiter` — the GUI-free throttling engine.
- :func:`list_processes` — snapshot of running processes.
- :func:`find_pids_by_name` — resolve PIDs from a process name.

The optional GUI lives in :mod:`network_limiter.gui` and requires the
``[gui]`` extra (PyQt6). Importing this package does **not** import PyQt6.
"""

from __future__ import annotations

from .core import (
    CONNECTION_REFRESH_SECONDS,
    FILTER,
    MAX_LIMIT_KBS,
    STATS_EMIT_SECONDS,
    NetworkLimiter,
    find_pids_by_name,
    list_processes,
)

__version__ = "1.0.0"

__all__ = [
    "NetworkLimiter",
    "find_pids_by_name",
    "list_processes",
    "FILTER",
    "MAX_LIMIT_KBS",
    "CONNECTION_REFRESH_SECONDS",
    "STATS_EMIT_SECONDS",
    "__version__",
]
