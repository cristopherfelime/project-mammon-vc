"""Decimal helpers for money and share quantities (plan 6.1, 6.11).

Every rounding in Mammon goes through this module, and every rounding has a direction
chosen so that an error costs the plan, never the account:

- fees and floors round UP to the cent (an estimate may overstate a cost, never understate);
- cash and budgets round DOWN to the cent (never claim money that is not there);
- share quantities round DOWN to the channel's precision (never buy more than planned).
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Final

CENT: Final = Decimal("0.01")
ZERO: Final = Decimal(0)


class NotANumber(ValueError):
    """A value that should be a finite number is missing, text, NaN or infinite (F1, F13)."""


def ceil_cent(value: Decimal) -> Decimal:
    """Round up to the cent: 0.301 becomes 0.31, -0.301 becomes -0.30."""
    return value.quantize(CENT, rounding=ROUND_CEILING)


def floor_cent(value: Decimal) -> Decimal:
    """Round down to the cent: 0.309 becomes 0.30, -0.301 becomes -0.31."""
    return value.quantize(CENT, rounding=ROUND_FLOOR)


def ceil_places(value: Decimal, places: int) -> Decimal:
    """Round up to `places` decimal places."""
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_CEILING)


def qty_step(decimals: int) -> Decimal:
    """The smallest share quantity a channel can express: 0.001 for 3, 0.0001 for 4."""
    if decimals not in (3, 4):
        raise ValueError(f"share quantities use 3 or 4 decimals, not {decimals}")
    return Decimal(1).scaleb(-decimals)


def trunc_qty(amount_usd: Decimal, ask: Decimal, decimals: int) -> Decimal:
    """Shares that `amount_usd` buys at `ask`, rounded down to the channel's precision."""
    if ask <= 0:
        raise ValueError("the ask must be positive")
    return (amount_usd / ask).quantize(qty_step(decimals), rounding=ROUND_FLOOR)


def to_decimal(value: object) -> Decimal:
    """A finite Decimal from what a broker library hands over, or NotANumber.

    The SDK sends the text 'N/A' for a field the server left out (F1), and numpy floats
    print as `np.float64(...)` (F13), so a float-like value goes through `float()` and
    its shortest text form. Booleans and None are refused: neither is a number here.
    """
    if value is None or isinstance(value, bool):
        raise NotANumber(f"expected a number, got {type(value).__name__}")
    try:
        if isinstance(value, Decimal):
            number = value
        elif isinstance(value, int):
            number = Decimal(value)
        elif isinstance(value, str):
            number = Decimal(value.strip())
        else:
            number = Decimal(repr(float(value)))  # type: ignore[arg-type]
    except (InvalidOperation, ValueError, TypeError) as error:
        raise NotANumber(f"expected a number, got {type(value).__name__}") from error
    if not number.is_finite():
        raise NotANumber("expected a finite number")
    if number and number.adjusted() > MAX_EXPONENT:
        # Nothing in this account is that large, and quantising such a value would raise
        # InvalidOperation instead of a schema error. Tiny values (a broker double such as
        # -2.7e-17) are kept: they quantise to zero without trouble.
        raise NotANumber("number out of the plausible range")
    return number


MAX_EXPONENT: Final = 15
