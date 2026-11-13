"""Offline integration tests for scripts/probe_opend.py using fake_moomoo."""

from __future__ import annotations

import importlib
import threading
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import pytest

_fake_moomoo = importlib.import_module("fake_moomoo")
NA = _fake_moomoo.NA
Scenario = _fake_moomoo.Scenario
make_fake_sdk = _fake_moomoo.make_fake_sdk
order_row = _fake_moomoo.order_row


def _make_cfg(probe_module: ModuleType, tmp_path: Path, **overrides: Any) -> Any:
    params: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 11111,
        "acc_suffix": "5157",
        "rsa_key_path": None,
        "out_dir": tmp_path / "raw",
        "report_path": tmp_path / "PROBE_REPORT.md",
        "history_days": 365,
        "max_cashflow_days": 45,
        "skip_bnm": False,
        "trade_password_configured": False,
    }
    params.update(overrides)
    return probe_module.Config(**params)


def _fake_bnm_factory(probe_module: ModuleType) -> Any:
    def _bnm(_day: str | None) -> Any:
        return probe_module.BnmRate(
            day="2026-11-12",
            session="1700",
            buying=Decimal("4.0750"),
            selling=Decimal("4.0860"),
            middle=Decimal("4.0805"),
        )

    return _bnm


def _noop_sleep(_seconds: float) -> None:
    return None


def _run_offline(
    probe_module: ModuleType,
    scenario: Any,
    cfg: Any,
    *,
    sdk: SimpleNamespace | None = None,
    only: str = "",
) -> tuple[int, Any, SimpleNamespace]:
    fake_sdk = sdk or make_fake_sdk(scenario)
    pacer = probe_module.Pacer({}, sleep=_noop_sleep)

    def fixed_now() -> datetime:
        now_val = scenario.now
        assert isinstance(now_val, datetime)
        return now_val

    def fixed_wall() -> float:
        return fixed_now().timestamp()

    def no_processes() -> list[Any]:
        return []

    code, probe = probe_module.run_probe(
        fake_sdk,
        cfg,
        probe_module.selected_steps(only),
        pacer=pacer,
        now_utc=fixed_now,
        wall=fixed_wall,
        bnm=_fake_bnm_factory(probe_module),
        processes=no_processes,
    )
    return code, probe, fake_sdk


def _steps_by_key(probe: Any) -> dict[str, Any]:
    return {step.key: step for step in probe.steps}


class TestProbeOfflineDefaultScenario:
    def test_default_scenario_outputs_and_identifier_masking(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        scenario = Scenario()
        cfg = _make_cfg(probe_module, tmp_path)

        code, probe, sdk = _run_offline(probe_module, scenario, cfg)

        assert code == 0
        steps = _steps_by_key(probe)
        assert steps["P8"].status == "partial"
        for key in ("P1", "P2", "P3", "P4", "P5", "P6", "P7", "P9", "P10", "P11"):
            assert steps[key].status == "ok", f"{key} unexpectedly {steps[key].status}"

        assert "4 of 5" in probe.answers["U3"]
        assert probe.answers["U6"].startswith("Yes")
        assert "MARGIN" in probe.answers["U7"]
        assert "1 paper account row(s), 1 with US market access" in probe.answers["U7"]
        assert probe.answers["U4"].startswith("Conversions found:")
        assert probe.facts.order_time_zone is not None
        assert probe.facts.order_time_zone.startswith("US Eastern")

        assert len(sdk.contexts) == 2
        assert all(ctx.closed for ctx in sdk.contexts)
        assert all(not ctx.forbidden_calls for ctx in sdk.contexts)

        raw_dir = cfg.out_dir / scenario.now.strftime("%Y%m%dT%H%M%SZ")
        raw_report = raw_dir / "PROBE_REPORT.md"
        assert cfg.report_path.is_file()
        assert raw_report.is_file()
        report = cfg.report_path.read_text(encoding="utf-8")
        assert raw_report.read_text(encoding="utf-8") == report

        raw_json_files = sorted(raw_dir.glob("P*.json"))
        assert len(raw_json_files) == 11

        # Full account, card, order, paper account, and cashflow reference numbers must stay hidden.
        sensitive_full_ids = [
            str(scenario.acc_id),
            scenario.uni_card_num,
            "5550001",
            "20261007000123456",
            *(order["order_id"] for order in scenario.orders),
        ]
        for secret in sensitive_full_ids:
            assert secret not in report

        for masked in ("…4321", "…5157", "…0001", "…3456"):
            assert masked in report

    def test_today_orders_masks_order_id_in_report(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        scenario = Scenario(
            today_orders=[
                order_row(
                    "FA1000000000000199",
                    "US.IVV",
                    "FILLED_ALL",
                    0.05,
                    0.05,
                    730.00,
                    "2026-11-13 09:45:00",
                )
            ]
        )
        cfg = _make_cfg(probe_module, tmp_path)

        code, _, _ = _run_offline(probe_module, scenario, cfg, only="P10")

        assert code == 0
        report = cfg.report_path.read_text(encoding="utf-8")
        assert "FA1000000000000199" not in report
        assert "…000199" in report


class TestProbeOfflineEdgeCases:
    def test_missing_funds_field_na_marks_p3_partial(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        scenario = Scenario(funds_blank={"my_cash"})
        cfg = _make_cfg(probe_module, tmp_path)

        code, probe, _ = _run_offline(probe_module, scenario, cfg)

        assert code == 0
        steps = _steps_by_key(probe)
        assert steps["P3"].status == "partial"
        assert any("my_cash (MYR frame)" in prob for prob in steps["P3"].problems)
        assert probe.facts.gross_usd is None
        assert probe.answers["U6"].startswith("Not determined:")

    def test_missing_funds_column_marks_p3_partial(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        scenario = Scenario()
        cfg = _make_cfg(probe_module, tmp_path)
        sdk = make_fake_sdk(scenario)
        orig_open_trade = sdk.OpenSecTradeContext

        def open_trade(
            filter_trdmarket: str = "HK",
            host: str = "127.0.0.1",
            port: int = 11111,
            is_encrypt: bool | None = None,
            security_firm: str = NA,
            ai_type: int = 0,
        ) -> Any:
            ctx = orig_open_trade(
                filter_trdmarket=filter_trdmarket,
                host=host,
                port=port,
                is_encrypt=is_encrypt,
                security_firm=security_firm,
                ai_type=ai_type,
            )
            orig_accinfo = ctx.accinfo_query

            def drop_my_cash(*args: Any, **kwargs: Any) -> tuple[int, Any]:
                ret, data = orig_accinfo(*args, **kwargs)
                if ret == 0 and isinstance(data, pd.DataFrame):
                    data = data.drop(columns=["my_cash"])
                return ret, data

            ctx.accinfo_query = drop_my_cash
            return ctx

        sdk.OpenSecTradeContext = open_trade
        code, probe, _ = _run_offline(probe_module, scenario, cfg, sdk=sdk)

        assert code == 0
        steps = _steps_by_key(probe)
        assert steps["P3"].status == "partial"
        assert any("my_cash (MYR frame)" in prob for prob in steps["P3"].problems)
        assert probe.facts.gross_usd is None

    def test_account_not_found_fails_p2_and_skips_dependents(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        scenario = Scenario()
        cfg = _make_cfg(probe_module, tmp_path, acc_suffix="9999")

        code, probe, _ = _run_offline(probe_module, scenario, cfg)

        assert code == 1
        steps = _steps_by_key(probe)
        assert steps["P2"].status == "failed"
        assert probe.answers["U7"].startswith("No real account ending in 9999 was found")
        for key in ("P3", "P4", "P7", "P8", "P9", "P10"):
            assert steps[key].status == "skipped"
        for key in ("P1", "P5", "P6", "P11"):
            assert steps[key].status == "ok"

    def test_one_failing_step_returns_exit_1_and_runs_rest(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        base = Scenario()
        scenario = Scenario(
            errors={"position_list_query": f"simulated position failure for {base.acc_id}"}
        )
        cfg = _make_cfg(probe_module, tmp_path)

        code, probe, _ = _run_offline(probe_module, scenario, cfg)

        assert code == 1
        steps = _steps_by_key(probe)
        assert steps["P4"].status == "failed"
        assert any("simulated position failure" in prob for prob in steps["P4"].problems)
        assert all(str(base.acc_id) not in prob for prob in steps["P4"].problems)
        assert any("…4321" in prob for prob in steps["P4"].problems)
        report = cfg.report_path.read_text(encoding="utf-8")
        assert str(base.acc_id) not in report
        assert steps["P8"].status == "partial"
        for key in ("P1", "P2", "P3", "P5", "P6", "P7", "P9", "P10", "P11"):
            assert steps[key].status == "ok"

    def test_only_runs_selected_and_always_run_steps(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        scenario = Scenario()
        cfg = _make_cfg(probe_module, tmp_path)

        code, probe, _ = _run_offline(probe_module, scenario, cfg, only="p5,P6")

        assert code == 0
        steps = _steps_by_key(probe)
        for key in ("P1", "P2", "P5", "P6"):
            assert steps[key].status == "ok"
        for key in ("P3", "P4", "P7", "P8", "P9", "P10", "P11"):
            assert steps[key].status == "skipped"
            assert "Not selected for this run." in steps[key].lines

        # Selecting P8 without P3 leaves FX undetermined in P8.
        cfg_p8 = _make_cfg(probe_module, tmp_path / "p8_only")
        code_p8, probe_p8, _ = _run_offline(probe_module, scenario, cfg_p8, only="P8")
        assert code_p8 == 0
        steps_p8 = _steps_by_key(probe_p8)
        assert steps_p8["P1"].status == "ok"
        assert steps_p8["P2"].status == "ok"
        assert steps_p8["P8"].status == "partial"
        assert "no exchange rate" in probe_p8.answers["U3"]

        with pytest.raises(probe_module.ProbeAbort, match="unknown probe name"):
            probe_module.selected_steps("P99")

    def test_keyboard_interrupt_returns_130_saves_completed_steps_and_closes(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        scenario = Scenario()
        cfg = _make_cfg(probe_module, tmp_path)
        sdk = make_fake_sdk(scenario)
        orig_open_trade = sdk.OpenSecTradeContext

        def open_trade(
            filter_trdmarket: str = "HK",
            host: str = "127.0.0.1",
            port: int = 11111,
            is_encrypt: bool | None = None,
            security_firm: str = NA,
            ai_type: int = 0,
        ) -> Any:
            ctx = orig_open_trade(
                filter_trdmarket=filter_trdmarket,
                host=host,
                port=port,
                is_encrypt=is_encrypt,
                security_firm=security_firm,
                ai_type=ai_type,
            )

            def raise_interrupt(*_args: Any, **_kwargs: Any) -> tuple[int, Any]:
                raise KeyboardInterrupt

            ctx.position_list_query = raise_interrupt
            return ctx

        sdk.OpenSecTradeContext = open_trade
        code, probe, _ = _run_offline(probe_module, scenario, cfg, sdk=sdk)

        assert code == 130
        assert all(ctx.closed for ctx in sdk.contexts)

        raw_dir = cfg.out_dir / scenario.now.strftime("%Y%m%dT%H%M%SZ")
        saved_names = sorted(path.name for path in raw_dir.glob("P*.json"))
        assert len(saved_names) == 3
        assert saved_names[0].startswith("P01_")
        assert saved_names[1].startswith("P02_")
        assert saved_names[2].startswith("P03_")

        report = cfg.report_path.read_text(encoding="utf-8")
        assert "(interrupted with Ctrl-C)" in report
        assert (raw_dir / "PROBE_REPORT.md").read_text(encoding="utf-8") == report
        assert len(probe.steps) == 4

    def test_handshake_timeout_quote_and_trade_cleanup(
        self,
        probe_module: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg = _make_cfg(probe_module, tmp_path)
        release_quote = threading.Event()
        release_trade = threading.Event()

        try:
            # Case 1: quote handshake times out inside run_probe.
            sdk_quote_hang = make_fake_sdk(Scenario())

            def hang_quote(**_kwargs: Any) -> Any:
                release_quote.wait(timeout=5.0)
                return None

            sdk_quote_hang.OpenQuoteContext = hang_quote
            monkeypatch.setattr(probe_module.open_contexts, "__defaults__", (0.05,))

            with pytest.raises(probe_module.ProbeAbort, match="quote handshake did not finish"):
                _run_offline(probe_module, Scenario(), cfg, sdk=sdk_quote_hang)

            # Case 2: quote succeeds, trade handshake times out -> quote must be closed.
            sdk_trade_hang = make_fake_sdk(Scenario())

            def hang_trade(**_kwargs: Any) -> Any:
                release_trade.wait(timeout=5.0)
                return None

            sdk_trade_hang.OpenSecTradeContext = hang_trade

            with pytest.raises(probe_module.ProbeAbort, match="trade handshake did not finish"):
                probe_module.open_contexts(sdk_trade_hang, cfg, timeout_s=0.05)

            assert len(sdk_trade_hang.contexts) == 1
            assert sdk_trade_hang.contexts[0].closed is True
        finally:
            release_quote.set()
            release_trade.set()

    def test_env_file_secret_values_do_not_leak_to_report_or_raw(
        self, probe_module: ModuleType, tmp_path: Path
    ) -> None:
        env_file = tmp_path / "fixture.env"
        env_file.write_text(
            "\n".join(
                [
                    "MOOMOO_HOST=127.0.0.1",
                    "MOOMOO_PORT=11111",
                    "MOOMOO_ACC_SUFFIX=5157",
                    "TRD_PWD_MD5=TEST_ONLY_SECRET_MD5",
                    "DISCORD_BOT_TOKEN=TEST_ONLY_DISCORD_TOKEN",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        raw_root = tmp_path / "raw_out"
        report_file = tmp_path / "report.md"
        args = probe_module.parse_args(
            [
                "--env-file",
                str(env_file),
                "--out-dir",
                str(raw_root),
                "--report",
                str(report_file),
            ]
        )
        cfg = probe_module.build_config(args, {})
        assert cfg.trade_password_configured is True

        scenario = Scenario()
        code, _, _ = _run_offline(probe_module, scenario, cfg, only="P1,P2")
        assert code == 0

        report_text = report_file.read_text(encoding="utf-8")
        assert "`TRD_PWD_MD5` is set" in report_text
        all_written = [report_text] + [
            path.read_text(encoding="utf-8") for path in raw_root.rglob("*") if path.is_file()
        ]
        for content in all_written:
            assert "TEST_ONLY_SECRET_MD5" not in content
            assert "TEST_ONLY_DISCORD_TOKEN" not in content
