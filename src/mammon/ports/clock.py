"""The clock port: the only way workflows learn the time or wait.

`domain/` never reads a clock; times are passed in. Workflows ask this port, so a test
can set the time to a holiday, an early close or a daylight-saving change and move it
forward without waiting.

FROZEN after phase 1 (AGENTS.md section 6). Propose a change to the owner before editing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable


@runtime_checkable
class ClockPort(Protocol):
    def now_utc(self) -> datetime:
        """The current time, timezone-aware, in UTC."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait. A test clock returns at once and moves its own time forward."""
        ...
