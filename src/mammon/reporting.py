"""`mammon report`: one block per recent session, from the ledger only (second plan WP-05).

For the nightly SHADOW table in two minutes, and to measure quote ages from real nights
(finding RF-10). It opens the ledger without migrating it and writes nothing. The account
id is never printed. `--redact` replaces dollar amounts with percentages and differences,
for pasting the output to an agent.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from mammon.adapters.persistence import SqliteRepo
from mammon.config.settings import Settings
from mammon.domain.calendar import NEW_YORK
from mammon.domain.contracts import AccountReviewSnapshot, InterrogationReport
from mammon.ports.repo import CycleRecord

REASON_SHADOW_BRIEF = "SHADOW_BRIEF_POSTED"
REASON_BRIEF_POSTED = "BRIEF_POSTED"


def _money(value: Decimal, redact: bool) -> str:
    return "$-" if redact else f"${value:.2f}"


def _outcome(repo: SqliteRepo, cycle: CycleRecord) -> str:
    reasons = [row.reason for row in repo.transitions(cycle.cycle_id)]
    if REASON_SHADOW_BRIEF in reasons:
        return "SHADOW_BRIEF"
    if cycle.outcome:
        return cycle.outcome
    if REASON_BRIEF_POSTED in reasons:
        return "BRIEF"
    return cycle.state.value


def _quote_age_s(snapshot: AccountReviewSnapshot) -> Decimal:
    oldest = min(p.quoted_at_utc for p in snapshot.positions)
    return Decimal(str(round((snapshot.captured_at_utc - oldest).total_seconds())))


def _snapshot_line(snapshot: AccountReviewSnapshot, redact: bool) -> str:
    own = snapshot.unleveraged_gross_cash_usd
    power = snapshot.broker_power_usd
    if redact:
        cash = f"power minus own cash {power - own:+.2f}"
    else:
        cash = f"own cash {_money(own, False)}, broker power {_money(power, False)}"
    bnm = "none" if snapshot.bnm_usdmyr_fx is None else f"{snapshot.bnm_usdmyr_fx:.4f}"
    return (
        f"    rate {snapshot.implied_usdmyr_fx:.4f} ({snapshot.fx_source}), BNM {bnm}; "
        f"oldest quote {_quote_age_s(snapshot)} s; clock skew {snapshot.clock_skew_seconds} s; "
        f"{cash}"
    )


def _brief_line(report: InterrogationReport, redact: bool) -> str:
    total = report.total_notional_usd
    if redact and total > 0:
        legs = ", ".join(
            f"{leg.code.split('.')[1]} {leg.target_notional_usd / total * 100:.0f}%"
            for leg in report.orders
        )
    else:
        legs = ", ".join(
            f"{leg.code.split('.')[1]} {_money(leg.target_notional_usd, False)}"
            for leg in report.orders
        )
    return (
        f"    plan {_money(report.deploy_budget_usd, redact)}: {legs or 'no legs'}; "
        f"fees {report.friction_ratio_pct}%"
    )


def session_block(repo: SqliteRepo, day: date, redact: bool) -> list[str]:
    cycles = sorted(repo.cycles_for_session(day), key=lambda c: c.created_at_utc)
    if not cycles:
        return []
    final = cycles[-1]
    shown = next(
        (c for c in reversed(cycles) if _outcome(repo, c) in ("SHADOW_BRIEF", "BRIEF")), final
    )
    lines = [f"{day} ({day:%a}): {len(cycles)} cycle(s), final {_outcome(repo, final)}"]
    snapshot = repo.get_snapshot(shown.cycle_id)
    if snapshot is not None:
        lines.append(_snapshot_line(snapshot, redact))
    stored = repo.get_interrogation(shown.cycle_id)
    if stored is not None and stored.report.orders:
        lines.append(_brief_line(stored.report, redact))
    start = datetime.combine(day, time(0, 0), tzinfo=NEW_YORK).astimezone(UTC)
    alerts = repo.alerts_between(start, start + timedelta(days=1))
    if alerts:
        lines.append("    alerts: " + ", ".join(f"{a.key} x{a.count}" for a in alerts))
    return lines


def report_lines(repo: SqliteRepo, today: date, *, days: int, redact: bool) -> Sequence[str]:
    lines: list[str] = []
    for offset in range(days):
        day = today - timedelta(days=offset)
        try:
            lines.extend(session_block(repo, day, redact))
        except Exception as error:  # one unreadable session never hides the others
            lines.append(f"{day}: could not be read ({type(error).__name__})")
    return lines or ["No cycle in the period."]


def report_command(settings: Settings, *, days: int, redact: bool) -> int:
    from mammon.app import ledger_path
    from mammon.ports.errors import RepoError

    path = ledger_path(settings)
    if not path.exists():
        print(f"No ledger at {path}.", file=sys.stderr)
        return 1
    try:
        repo = SqliteRepo(path, migrate=False)
    except RepoError as error:
        print(f"Ledger: {error}", file=sys.stderr)
        return 2
    try:
        today = datetime.now(UTC).astimezone(NEW_YORK).date()
        print("\n".join(report_lines(repo, today, days=days, redact=redact)))
    finally:
        repo.close()
    return 0
