"""The exchange-rate port: Bank Negara's published USD/MYR rate.

The broker's own rate comes from the account figures (spec 2.1). This port supplies the
independent rate that gate G10 checks it against, and the fallback when the account is
too small to imply a rate (plan 6.9). Fetching it is I/O, so it sits behind a port.

FROZEN after phase 1 (AGENTS.md section 6). Propose a change to the owner before editing.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Protocol, runtime_checkable

from pydantic import Field

from mammon.domain.contracts import Contract, UtcDatetime


class ReferenceRate(Contract):
    """Ringgit per US dollar as Bank Negara published it."""

    usdmyr: Decimal = Field(gt=0)
    rate_date: date  # the day the rate is for
    session: str  # Bank Negara's session, e.g. 1700
    fetched_at_utc: UtcDatetime


@runtime_checkable
class FxRatePort(Protocol):
    def reference_usdmyr(self) -> ReferenceRate | None:
        """The latest published middle rate, or None when Bank Negara cannot be reached.

        Never raises for a network failure: a missing cross-check is a normal case that
        gate G10 handles.
        """
        ...
