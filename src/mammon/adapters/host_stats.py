"""Memory figures of the host, for `/mammon status` (owner's VM notice, 2026-11-19).

Read from Linux's `/proc` only: this process's resident memory, OpenD's (every process
named `OpenD`, summed), the machine's available memory and the swap in use. Nothing is
sent anywhere. On a system without `/proc`, or when a figure cannot be read, the line is
left out; this never raises.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Final

PROC: Final = Path("/proc")
OPEND_NAME: Final = "OpenD"


def _kib(text: str, field: str) -> int | None:
    """The value in KiB of `field:` in a /proc status or meminfo text."""
    for line in text.splitlines():
        if line.startswith(f"{field}:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def process_rss_kib(pid: int | str, proc: Path = PROC) -> int | None:
    text = _read(proc / str(pid) / "status")
    return None if text is None else _kib(text, "VmRSS")


def opend_rss_kib(proc: Path = PROC) -> int | None:
    """The summed resident memory of every process named OpenD, or None if none runs."""
    try:
        entries = list(proc.iterdir())
    except OSError:
        return None
    total, found = 0, False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        if (_read(entry / "comm") or "").strip() != OPEND_NAME:
            continue
        rss = process_rss_kib(entry.name, proc)
        if rss is not None:
            total, found = total + rss, True
    return total if found else None


def _mb(kib: int) -> str:
    return f"{kib / 1024:.0f} MB"


def memory_lines(proc: Path = PROC, pid: int | None = None) -> Sequence[str]:
    """Up to four short lines; empty where /proc is missing."""
    lines: list[str] = []
    own = process_rss_kib(os.getpid() if pid is None else pid, proc)
    if own is not None:
        lines.append(f"Bot memory: {_mb(own)}")
    opend = opend_rss_kib(proc)
    lines.append(f"OpenD memory: {_mb(opend)}" if opend is not None else "OpenD memory: not found")
    meminfo = _read(proc / "meminfo")
    if meminfo is not None:
        available = _kib(meminfo, "MemAvailable")
        if available is not None:
            lines.append(f"Machine memory available: {_mb(available)}")
        total, free = _kib(meminfo, "SwapTotal"), _kib(meminfo, "SwapFree")
        if total is not None and free is not None:
            lines.append(f"Swap used: {_mb(total - free)} of {_mb(total)}")
    if own is None and opend is None and meminfo is None:
        return ()
    return tuple(lines)
