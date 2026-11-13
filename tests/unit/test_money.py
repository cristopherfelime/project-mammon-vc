"""domain/money.py: rounding directions and number parsing (plan 6.11, findings F1, F13)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from mammon.domain.money import (
    NotANumber,
    ceil_cent,
    ceil_places,
    floor_cent,
    qty_step,
    to_decimal,
    trunc_qty,
)

D = Decimal


@pytest.mark.parametrize(
    ("value", "up", "down"),
    [
        ("0.301", "0.31", "0.30"),
        ("0.30", "0.30", "0.30"),
        ("-0.301", "-0.30", "-0.31"),
        ("1.2899999", "1.29", "1.28"),
    ],
)
def test_cents_round_in_the_stated_direction(value: str, up: str, down: str) -> None:
    assert ceil_cent(D(value)) == D(up)
    assert floor_cent(D(value)) == D(down)


def test_stamp_duty_style_rounding_goes_up() -> None:
    assert ceil_places(D(1) / D("4.08"), 4) == D("0.2451")
    assert ceil_places(D("0.24500001"), 4) == D("0.2451")


def test_quantities_round_down_to_the_channel() -> None:
    assert trunc_qty(D("40.16"), D("731.68"), 4) == D("0.0548")
    assert trunc_qty(D("40.16"), D("731.68"), 3) == D("0.054")
    assert trunc_qty(D("75.56"), D("75.56"), 4) == D("1.0000")


def test_only_three_or_four_decimals_exist() -> None:
    assert qty_step(3) == D("0.001")
    assert qty_step(4) == D("0.0001")
    with pytest.raises(ValueError):
        qty_step(2)
    with pytest.raises(ValueError):
        trunc_qty(D(10), D(0), 4)


class _NumpyLikeFloat:
    """Stands in for numpy.float64, whose repr is np.float64(...) under numpy 2 (F13)."""

    def __float__(self) -> float:
        return 0.1

    def __repr__(self) -> str:
        return "np.float64(0.1)"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(D("1.50"), D("1.50")), (3, D(3)), (" 2.5 ", D("2.5")), (0.1, D("0.1"))],
)
def test_numbers_are_read_exactly(value: object, expected: Decimal) -> None:
    assert to_decimal(value) == expected


def test_numpy_floats_go_through_their_float_value() -> None:
    assert to_decimal(_NumpyLikeFloat()) == D("0.1")


@pytest.mark.parametrize(
    "value", ["N/A", "", None, True, float("nan"), float("inf"), "NaN", D("Infinity"), object()]
)
def test_anything_that_is_not_a_finite_number_is_refused(value: object) -> None:
    with pytest.raises(NotANumber):
        to_decimal(value)


@pytest.mark.parametrize("value", ["1e999999", "1E16"])
def test_numbers_far_outside_any_account_figure_are_refused(value: str) -> None:
    # Review finding L5: quantising such a value would crash instead of halting cleanly.
    with pytest.raises(NotANumber):
        to_decimal(value)


def test_zero_and_ordinary_figures_pass_the_range_check() -> None:
    assert to_decimal("0") == 0
    assert to_decimal("999999999999999") == D("999999999999999")


def test_a_tiny_broker_double_is_kept_and_rounds_to_zero() -> None:
    # Re-review: a leftover like -2.7e-17 in a cash field must not become a schema halt.
    tiny = to_decimal(-2.7e-17)
    assert tiny == D("-2.7E-17")
    assert floor_cent(tiny) == D("-0.01")
    assert ceil_cent(tiny) == D("0.00")
