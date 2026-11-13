"""Unit tests for pure helpers and configuration parsing in scripts/probe_opend.py."""

from __future__ import annotations

from datetime import date
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest


def _trunc_4(qty: Decimal) -> Decimal:
    return qty.quantize(Decimal("0.0001"), rounding=ROUND_FLOOR)


class TestToDec:
    def test_valid_numeric_inputs(self, probe_module: ModuleType) -> None:
        to_dec = probe_module.to_dec

        assert to_dec(Decimal("12.3400")) == Decimal("12.3400")
        assert to_dec(0) == Decimal(0)
        assert to_dec(-42) == Decimal(-42)
        assert to_dec(1.25) == Decimal("1.25")
        assert to_dec("0.0548") == Decimal("0.0548")
        assert to_dec("  -440.77  ") == Decimal("-440.77")

    def test_numpy_scalars_per_f13(self, probe_module: ModuleType) -> None:
        """NumPy 2 repr() wraps values as np.float64(...); to_dec must unwrap them."""
        to_dec = probe_module.to_dec

        assert repr(np.float64(731.68)).startswith("np.float64(")
        assert to_dec(np.float64(731.68)) == Decimal("731.68")
        assert to_dec(np.float64(0.0548)) == Decimal("0.0548")
        assert to_dec(np.int64(5157)) == Decimal(5157)

    @pytest.mark.parametrize(
        "value",
        [
            None,
            True,
            False,
            "N/A",
            "",
            "   ",
            "NaN",
            "Infinity",
            "-inf",
            "not-a-number",
            "1,000.00",
            float("nan"),
            float("inf"),
            float("-inf"),
            np.float64("nan"),
            np.float64("inf"),
            np.float64("-inf"),
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            Decimal("sNaN"),
            object(),
        ],
    )
    def test_missing_non_finite_and_invalid_values(
        self, probe_module: ModuleType, value: object
    ) -> None:
        assert probe_module.to_dec(value) is None

    def test_decimals_of(self, probe_module: ModuleType) -> None:
        decimals_of = probe_module.decimals_of

        assert decimals_of("0.0548") == 4
        assert decimals_of(np.float64(0.0548)) == 4
        assert decimals_of("2.0000") == 0
        assert decimals_of("N/A") is None


class TestMasking:
    def test_mask_tail(self, probe_module: ModuleType) -> None:
        mask_tail = probe_module.mask_tail

        assert mask_tail(281756455998014321) == "…4321"
        assert mask_tail("1001289300635157") == "…5157"
        assert mask_tail("FA1000000000000101", 6) == "…000101"
        assert mask_tail("N/A") == "N/A"
        assert mask_tail(None) == "N/A"
        assert mask_tail("") == "N/A"
        assert mask_tail("   ") == "N/A"
        assert mask_tail("42") == "…42"

    def test_mask_digit_runs(self, probe_module: ModuleType) -> None:
        mask_digit_runs = probe_module.mask_digit_runs

        assert mask_digit_runs("MYR to USD ref 20261007000123456") == "MYR to USD ref …3456"
        assert mask_digit_runs("123456") == "…3456"
        assert mask_digit_runs("12345") == "12345"
        assert mask_digit_runs("acct 12345678 and ref 9876543210") == "acct …5678 and ref …3210"
        assert mask_digit_runs("plain text without digits") == "plain text without digits"


class TestFeeModelV1:
    @pytest.mark.parametrize(
        ("legs", "expected_total"),
        [
            (
                (("75.56", "30.00"),),
                Decimal("0.5451"),
            ),
            (
                (("75.56", "30.55"), ("66.02", "9.45")),
                Decimal("0.9002"),
            ),
            (
                (("731.68", "14.06"), ("75.56", "33.53"), ("66.02", "12.41")),
                Decimal("1.3453"),
            ),
            (
                (("731.68", "40.16"), ("75.56", "42.23"), ("66.02", "21.11")),
                Decimal("1.7653"),
            ),
            (
                (("731.68", "128.07"), ("75.56", "71.52"), ("66.02", "50.41")),
                Decimal("2.9353"),
            ),
        ],
    )
    def test_plan_fixture_a_totals(
        self,
        probe_module: ModuleType,
        legs: tuple[tuple[str, str], ...],
        expected_total: Decimal,
    ) -> None:
        """Reproduce FABLE_PLANS.md §6.11 fixture A fee totals at FX 4.08 and 4 decimals."""
        fx = Decimal("4.08")
        total_fee = Decimal(0)
        for ask_text, alloc_text in legs:
            ask = Decimal(ask_text)
            alloc = Decimal(alloc_text)
            qty = _trunc_4(alloc / ask)
            executed_amount = qty * ask
            estimate = probe_module.fee_model_v1(executed_amount, qty, fx)
            assert estimate.commission == Decimal(0)
            assert estimate.settlement == Decimal(0)
            assert estimate.stamp_myr == Decimal(1)
            assert estimate.stamp_usd == Decimal("0.2451")
            total_fee += estimate.total

        assert total_fee == expected_total

    def test_fractional_platform_cap_and_whole_share_tier(self, probe_module: ModuleType) -> None:
        fee_model_v1 = probe_module.fee_model_v1
        fx = Decimal("4.08")

        # Fractional order >= $100 caps platform fee at $0.99.
        frac_capped = fee_model_v1(Decimal("128.0440"), Decimal("0.1750"), fx)
        assert frac_capped.commission == Decimal(0)
        assert frac_capped.platform == Decimal("0.99")
        assert frac_capped.settlement == Decimal(0)
        assert frac_capped.total == Decimal("1.2351")

        # Whole-share tier (>= 1 share): 0.03% commission (min $0.01), $0.99 platform,
        # settlement min(ceil_cent(0.01 * amount), ceil_cent(0.003003 * qty)).
        small_whole = fee_model_v1(Decimal("20.00"), Decimal("1.0"), fx)
        assert small_whole.commission == Decimal("0.01")
        assert small_whole.platform == Decimal("0.99")
        assert small_whole.settlement == Decimal("0.01")
        assert small_whole.stamp_myr == Decimal(1)

        two_shares = fee_model_v1(Decimal("128.00"), Decimal("2.0"), fx)
        assert two_shares.commission == Decimal("0.04")
        assert two_shares.platform == Decimal("0.99")
        assert two_shares.settlement == Decimal("0.01")
        assert two_shares.stamp_myr == Decimal(1)

        # Settlement capped by 1% of notional when qty * 0.003003 exceeds 1%.
        settle_capped = fee_model_v1(Decimal("1.50"), Decimal("10.0"), fx)
        assert settle_capped.settlement == Decimal("0.02")

        # Stamp duty steps per RM 1,000 and caps at RM 200.
        two_k = fee_model_v1(Decimal("300.00"), Decimal("4.0"), fx)
        assert two_k.stamp_myr == Decimal(2)

        huge = fee_model_v1(Decimal("60000.00"), Decimal("80.0"), fx)
        assert huge.stamp_myr == Decimal(200)


class TestReadEnvFile:
    def test_parses_comments_quotes_exports_and_masks_secret_keys(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        env_file = tmp_path / "fixture.env"
        env_file.write_text(
            "\n".join(
                [
                    "# Header comment",
                    "",
                    "INVALID_LINE_WITHOUT_EQUALS",
                    "MOOMOO_HOST=   # comment after blank value",
                    "export MOOMOO_PORT=11112 # inline comment",
                    'export   RSA_KEY_PATH="/tmp/my # key.pem"',
                    "MOOMOO_ACC_SUFFIX='5157'",
                    "TRD_PWD_MD5=   # leave empty below LIVE_API",
                    "DISCORD_BOT_TOKEN=should_not_be_collected",
                    "MAMMON_STAGE=DEV",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        values, trade_password = probe_module.read_env_file(env_file)

        assert values == {
            "MOOMOO_HOST": "",
            "MOOMOO_PORT": "11112",
            "RSA_KEY_PATH": "/tmp/my # key.pem",
            "MOOMOO_ACC_SUFFIX": "5157",
        }
        assert "DISCORD_BOT_TOKEN" not in values
        assert "TRD_PWD_MD5" not in values
        assert trade_password is False

    def test_detects_non_empty_trade_password_without_storing_it(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        env_file = tmp_path / "armed.env"
        env_file.write_text(
            'export TRD_PWD_MD5="dummy-hash-for-test"\nMOOMOO_HOST=127.0.0.1\n',
            encoding="utf-8",
        )

        values, trade_password = probe_module.read_env_file(env_file)

        assert trade_password is True
        assert values == {"MOOMOO_HOST": "127.0.0.1"}
        assert "TRD_PWD_MD5" not in values

    def test_empty_quoted_trade_password_is_false(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        env_file = tmp_path / "empty_pwd.env"
        env_file.write_text('TRD_PWD_MD5=""\n', encoding="utf-8")

        values, trade_password = probe_module.read_env_file(env_file)

        assert values == {}
        assert trade_password is False

    def test_missing_file_returns_empty(self, probe_module: ModuleType, tmp_path: Path) -> None:
        values, trade_password = probe_module.read_env_file(tmp_path / "missing.env")

        assert values == {}
        assert trade_password is False


class TestParseBnm:
    def test_valid_middle_rate_dict_and_list(self, probe_module: ModuleType) -> None:
        payload = {
            "data": {
                "currency_code": "USD",
                "rate": {
                    "date": "2026-11-12",
                    "buying_rate": "4.0750",
                    "selling_rate": "4.0860",
                    "middle_rate": "4.0805",
                },
            },
            "meta": {"session": "1700"},
        }

        parsed = probe_module.parse_bnm(payload)
        assert parsed is not None
        assert parsed.day == "2026-11-12"
        assert parsed.session == "1700"
        assert parsed.middle == Decimal("4.0805")
        assert parsed.rate == Decimal("4.0805")

        list_payload = {"data": [payload["data"]], "meta": {"session": "1700"}}
        parsed_list = probe_module.parse_bnm(list_payload)
        assert parsed_list == parsed

    def test_null_middle_rate_falls_back_to_bid_ask_mean_per_f12(
        self, probe_module: ModuleType
    ) -> None:
        """BNM 11:30 session leaves middle_rate null; BnmRate.rate averages buying & selling."""
        payload = {
            "data": {
                "rate": {
                    "date": "2026-11-13",
                    "buying_rate": "4.0700",
                    "selling_rate": "4.0900",
                    "middle_rate": None,
                }
            },
            "meta": {"session": "1130"},
        }

        parsed = probe_module.parse_bnm(payload)
        assert parsed is not None
        assert parsed.middle is None
        assert parsed.buying == Decimal("4.0700")
        assert parsed.selling == Decimal("4.0900")
        assert parsed.rate == Decimal("4.0800")

    def test_null_middle_and_missing_side_yields_none_rate(self, probe_module: ModuleType) -> None:
        payload = {
            "data": {
                "rate": {
                    "date": "2026-11-13",
                    "buying_rate": "4.0700",
                    "selling_rate": None,
                    "middle_rate": None,
                }
            }
        }

        parsed = probe_module.parse_bnm(payload)
        assert parsed is not None
        assert parsed.session == ""
        assert parsed.rate is None

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            "bad",
            [],
            {},
            {"data": None},
            {"data": []},
            {"data": "bad"},
            {"data": {}},
            {"data": {"rate": None}},
            {"data": {"rate": "bad"}},
        ],
    )
    def test_malformed_payloads_return_none(
        self, probe_module: ModuleType, payload: object
    ) -> None:
        assert probe_module.parse_bnm(payload) is None


class TestZonePacerAndCalendar:
    def test_infer_order_time_zone(self, probe_module: ModuleType) -> None:
        infer = probe_module.infer_order_time_zone

        assert infer([]) == "undetermined (no order under one share to judge from)"
        assert infer(["not-a-timestamp", 123]) == (
            "undetermined (no order under one share to judge from)"
        )
        assert infer(["2026-10-06 10:15:22", "2026-10-06 10:16:01"]).startswith("US Eastern (")
        assert infer(["2026-10-06 16:30:00", "2026-10-06 18:45:00"]).startswith("UTC (")
        assert infer(["2026-10-06 22:40:00", "2026-10-07 02:15:00"]).startswith("Malaysia (")
        assert infer(["2026-10-06 14:30:00"]).startswith("ambiguous between US Eastern and UTC")
        assert infer(["2026-10-06 10:00:00", "2026-10-06 18:00:00"]).startswith("undetermined (")

    def test_pacer_enforces_intervals_and_default(self, probe_module: ModuleType) -> None:
        now = 100.0
        sleeps: list[float] = []

        def fake_clock() -> float:
            return now

        def fake_sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        pacer = probe_module.Pacer({"accinfo_query": 3.2}, sleep=fake_sleep, clock=fake_clock)

        # First call never sleeps.
        pacer.wait("accinfo_query")
        assert sleeps == []

        # Calling 1.0 s later sleeps the remaining 2.2 s.
        now += 1.0
        pacer.wait("accinfo_query")
        assert len(sleeps) == 1
        assert sleeps[0] == pytest.approx(2.2)

        # Different API paces independently using default 0.5 s interval.
        pacer.wait("unknown_api")
        assert len(sleeps) == 1
        now += 0.2
        pacer.wait("unknown_api")
        assert len(sleeps) == 2
        assert sleeps[1] == pytest.approx(0.3)

        # Sufficient elapsed time needs no sleep.
        now += 4.0
        pacer.wait("accinfo_query")
        assert len(sleeps) == 2

    def test_calendar_view_within_f11_range_and_out_of_range(
        self, probe_module: ModuleType
    ) -> None:
        """Respect F11: exchange-calendars default XNYS range extends one year ahead."""
        view = probe_module.calendar_view(date(2026, 11, 13), date(2027, 1, 10))
        assert view is not None
        sessions, early = view

        assert "2026-11-25" in sessions
        assert "2026-11-25" not in early
        assert "2026-11-26" not in sessions  # Thanksgiving
        assert "2026-11-27" in sessions
        assert "2026-11-27" in early
        assert "2026-12-24" in sessions
        assert "2026-12-24" in early
        assert "2026-12-25" not in sessions  # Christmas
        assert "2027-01-01" not in sessions  # New Year's Day
        assert "2026-11-14" not in sessions  # Saturday

        # Beyond default calendar end (2027-11-12) returns None safely.
        assert probe_module.calendar_view(date(2030, 1, 1), date(2030, 1, 10)) is None
