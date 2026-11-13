"""Failures a port can raise.

Workflows catch these and turn each into a skip, a wait or a halt (plan 6.16). Adapters
raise them instead of their library's own exceptions, so no workflow ever needs to know
which SDK or database sits behind a port.

Messages must never contain a full account number, a token or a password. Adapters mask
identifiers before they build a message.
"""

from __future__ import annotations


class PortError(Exception):
    """Base of every failure raised through a port."""


# --- broker ---------------------------------------------------------------


class BrokerUnavailable(PortError):
    """OpenD cannot be reached, is logged out, or did not answer in time. A wait."""


class QuotesUnavailable(PortError):
    """A quote the plan needs is missing or the quote right was lost. A wait."""


class AccountMismatch(PortError):
    """The account ending 5157 is missing, inactive, or not at Moomoo Malaysia. A halt."""


class SchemaDrift(PortError):
    """A field the formulas need is missing or is not a finite number. A halt.

    The SDK shows a field the server did not send as the text 'N/A' (probe finding F1).
    """


class StageError(PortError):
    """A privileged broker call was attempted below stage LIVE_API.

    Raised before the SDK is touched (plan 6.2, invariant I3).
    """


class OrderRejected(PortError):
    """The broker refused an order placed through the API channel.

    `fractional_related` is true when the refusal concerns the quantity or fractional
    shares. That switches the cycle to the manual order card (plan 6.14).
    """

    def __init__(self, message: str, *, fractional_related: bool) -> None:
        super().__init__(message)
        self.fractional_related = fractional_related


# --- notifier -------------------------------------------------------------


class NotifierUnavailable(PortError):
    """Discord cannot be reached or refused the message."""


# --- ledger ---------------------------------------------------------------


class RepoError(PortError):
    """Base of the ledger's refusals. Each one protects an invariant."""


class CycleAlreadyOpen(RepoError):
    """A cycle is still open, so another cannot start (invariant I6)."""


class StaleState(RepoError):
    """The cycle is not in the state the caller expected, so the transition was refused."""


class DuplicateApprovedCycle(RepoError):
    """A cycle was already approved for this session date (invariant I8)."""


class MissingApproval(RepoError):
    """An order intent was offered without passed gates and a matching approval (invariant I5)."""


class AlreadyDecided(RepoError):
    """The approval request already has a decision."""
