"""Thread-safe STATUS lines for studio upload progress."""

from __future__ import annotations

import sys
import threading
from typing import Any

_lock = threading.Lock()
_lines: list[str] = []
_active = False


def begin_session() -> None:
    global _lines, _active
    with _lock:
        _lines = []
        _active = True
    log_status("Starting workbook processing session...")


def end_session() -> None:
    global _active
    with _lock:
        _active = False


def log_status(message: str) -> None:
    line = message if message.startswith("STATUS: ") else f"STATUS: {message}"
    print(line, file=sys.stdout, flush=True)
    with _lock:
        _lines.append(line)
        if len(_lines) > 250:
            del _lines[:-250]


def get_status_snapshot() -> dict[str, Any]:
    with _lock:
        current = _lines[-1] if _lines else None
        return {
            "active": _active,
            "lines": list(_lines),
            "current": current,
            "count": len(_lines),
        }
