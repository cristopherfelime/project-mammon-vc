"""The daily review: from the poll to a brief, or to a skip, a wait or a halt (plan 6.6).

Order of work, cheapest refusal first. None of the first checks reads the broker or
creates a cycle, so an ordinary closed day leaves one log line and nothing else:

1. paused (`/mammon pause`), or a standing halt that needs `/mammon resume`;
2. another cycle is open (invariant I6): the poll leaves it alone;
3. quiet hours (plan 6.8): no new brief is raised;
4. the session: calendar and broker merged cautiously; closed, or outside the review
   window (open + 5 minutes to `approve_by`): skip (invariant I7);
5. the session limits of G7: already approved, aborted, or three briefs today.

Then a cycle is created (REVIEWING), the snapshot taken, the report built with every gate,
and a brief posted, each transition written before its side effect (A14).

Every attempt, on every path out, is recorded in the `last_review` fact (second plan
WP-02 d): the re-poll rules read it. A re-poll (`trigger="REPOLL"`) that ends as a skip
with the same code as the attempt before it in the session, or repeats `BELOW_MINIMUM`
within the same session, posts nothing (WP-02 e).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

from mammon.domain.calendar import in_review_window, to_malaysia
from mammon.domain.contracts import (
    AccountReviewSnapshot,
    BotState,
    ExecChannel,
    OutcomeClass,
    Stage,
    hash_approval_token,
)
from mammon.domain.gates import Interrogation, build_report
from mammon.ports.errors import CycleAlreadyOpen, NotifierUnavailable, PortError, RepoError
from mammon.ports.notifier import BriefCard
from mammon.ports.repo import FACT_PAUSED, ApprovalRecord, CycleRecord
from mammon.workflows.context import (
    REASON_BRIEF_POSTED,
    REASON_SHADOW_BRIEF,
    Deps,
    announce,
    end_cycle,
    last_review,
    log,
    record_review,
    session_day,
    session_facts,
    session_for,
    standing_halt,
)
from mammon.workflows.snapshot import SnapshotFailure, classify, take_snapshot

# Waits that a successful review shows to be over: their alerts are resolved.
CLEARING_WAITS: Final = (
    "OPEND_UNAVAILABLE",
    "QUOTES_UNAVAILABLE",
    "SNAPSHOT_UNAVAILABLE",
    "FLOAT_PENDING",
    "MARKET_NOT_LIVE",
    "CLOCK_SKEW",
    "FX_OUT_OF_BAND",
    "FX_MISMATCH_BNM",
    "RINGGIT_DEBIT_ABOVE_LIMIT",
    "QUOTE_NO_BID",
    "QUOTE_CROSSED",
    "QUOTE_SPREAD_TOO_WIDE",
    "QUOTE_STALE",
    "QUOTE_NO_PREVIOUS_CLOSE",
    "QUOTE_PRICE_JUMP",
)


@dataclass(frozen=True)
class ReviewResult:
    """What one poll did. `code` is the reason or the step reached."""

    code: str
    cycle_id: str | None = None
    briefed: bool = False


REPOLL: Final = "REPOLL"


def _muted_skips(deps: Deps, day: date, trigger: str) -> frozenset[str]:
    """Skip codes muted on this re-poll: the prior attempt, plus any session BELOW_MINIMUM."""
    if trigger != REPOLL:
        return frozenset()
    muted: set[str] = set()
    previous = last_review(deps)
    if previous is not None and previous.session == day:
        muted.add(previous.code)
    if any(
        c.stage is deps.settings.stage
        and not c.is_open
        and c.outcome == "BELOW_MINIMUM"
        and c.outcome_class is OutcomeClass.SKIP
        for c in deps.repo.cycles_for_session(day)
    ):
        muted.add("BELOW_MINIMUM")
    return frozenset(muted)


async def run_review(deps: Deps, *, trigger: str = "POLL") -> ReviewResult:
    """One review attempt at the clock's current time, recorded in `last_review`."""
    now = deps.clock.now_utc()
    day = session_day(now)
    muted = _muted_skips(deps, day, trigger)
    code = "UNEXPECTED_ERROR"
    try:
        result = await _review(deps, now, muted)
        code = result.code
        return result
    finally:
        record_review(deps, at_utc=now, session=day, code=code, trigger=trigger)


async def _review(deps: Deps, now: datetime, muted: frozenset[str]) -> ReviewResult:
    repo = deps.repo

    if repo.get_fact(FACT_PAUSED) == "true":
        return ReviewResult("PAUSED")
    halted = standing_halt(deps)
    if halted:
        return ReviewResult(f"STANDING_HALT:{halted}")
    if repo.open_cycle() is not None:
        return ReviewResult("CYCLE_ALREADY_OPEN")
    if deps.settings.quiet_hours_myt.contains(to_malaysia(now).time().replace(tzinfo=None)):
        return ReviewResult("QUIET_HOURS")

    day = session_day(now)
    try:
        lookup = await session_for(deps, day)
    except PortError as error:
        failure = classify(error)
        await announce(deps, failure.outcome, failure.reason, None)
        return ReviewResult(failure.reason)
    if lookup.disagreement:
        await announce(
            deps,
            OutcomeClass.WAIT,
            f"CALENDAR_DISAGREES_{day:%Y%m%d}",
            None,
            ("The exchange calendar and the broker disagree; I used the more cautious one.",),
        )
    session_windows = lookup.windows
    if session_windows is None:
        if "MARKET_CLOSED" not in muted:
            await announce(deps, OutcomeClass.SKIP, "MARKET_CLOSED", None)
        return ReviewResult("MARKET_CLOSED")
    if not in_review_window(now, session_windows, approved=False):
        return ReviewResult("OUTSIDE_SESSION_WINDOW")

    facts = session_facts(deps, day)
    for flag, reason in (
        (facts.approved_this_session, "ALREADY_APPROVED_THIS_SESSION"),
        (facts.aborted_this_session, "ABORTED_THIS_SESSION"),
        (facts.briefs_this_session >= 3, "BRIEF_LIMIT_REACHED"),
    ):
        if flag:
            if reason not in muted:
                await announce(deps, OutcomeClass.SKIP, reason, None)
            return ReviewResult(reason)

    cycle = await _create_cycle(deps, now)
    if cycle is None:
        return ReviewResult("CYCLE_ALREADY_OPEN")
    cycle_id = cycle.cycle_id

    try:
        snapshot = await take_snapshot(deps, cycle_id, now)
    except SnapshotFailure as failure:
        await end_cycle(
            deps,
            cycle_id,
            from_state=BotState.REVIEWING,
            reason=failure.reason,
            outcome=failure.outcome,
            lines=(failure.detail,) if failure.detail else (),
        )
        return ReviewResult(failure.reason, cycle_id)
    repo.save_snapshot(snapshot)
    repo.transition(
        cycle_id,
        from_state=BotState.REVIEWING,
        to_state=BotState.INTERROGATING,
        reason="SNAPSHOT_STORED",
        payload_json="{}",
        at_utc=now,
    )

    interrogation = build_report(
        snapshot,
        channel=cycle.exec_channel,
        session_windows=session_windows,
        now_utc=now,
        limits=deps.limits,
        facts=facts,
        entry_mode=deps.settings.card_entry_mode,
    )
    # A wait is over once its own condition passed, whatever the plan (review M3).
    failing = {failure.reason for failure in interrogation.gates.failures}
    for reason in CLEARING_WAITS:
        if reason not in failing:
            deps.desk.resolve(f"WAIT:{reason}")
    return await _brief_or_end(deps, cycle, snapshot, interrogation, muted)


async def _create_cycle(deps: Deps, now: datetime) -> CycleRecord | None:
    day = session_day(now)
    stage = deps.settings.stage
    channel = deps.channel()
    for _ in range(5):
        cycle = CycleRecord(
            cycle_id=f"{day:%Y%m%d}-{deps.suffix()}",
            session_date_et=day,
            stage=stage,
            exec_channel=channel,
            state=BotState.REVIEWING,
            created_at_utc=now,
            updated_at_utc=now,
        )
        try:
            deps.repo.create_cycle(cycle)
            return cycle
        except CycleAlreadyOpen:
            return None
        except RepoError:  # the random suffix was taken: try another
            continue
    raise RepoError("could not find a free cycle id")


async def _brief_or_end(
    deps: Deps,
    cycle: CycleRecord,
    snapshot: AccountReviewSnapshot,
    interrogation: Interrogation,
    muted: frozenset[str] = frozenset(),
) -> ReviewResult:
    repo = deps.repo
    report = interrogation.report
    cycle_id = cycle.cycle_id
    now = deps.clock.now_utc()

    if not report.is_actionable:
        outcome = interrogation.outcome or OutcomeClass.SKIP
        reason = report.halt_reason or "NOTHING_TO_BUY"
        repo.save_interrogation(report)
        await end_cycle(
            deps,
            cycle_id,
            from_state=BotState.INTERROGATING,
            reason=reason,
            outcome=outcome,
            quiet=outcome is OutcomeClass.SKIP and reason in muted,
        )
        return ReviewResult(reason, cycle_id)

    if deps.settings.stage is Stage.SHADOW:
        # SHADOW: the brief without buttons; nothing can be approved (plan 6.2). DEV posts
        # the full brief, tagged [DEV], against the fake broker.
        repo.save_interrogation(report)
        repo.transition(
            cycle_id,
            from_state=BotState.INTERROGATING,
            to_state=BotState.IDLE,
            reason=REASON_SHADOW_BRIEF,
            payload_json="{}",
            at_utc=now,
        )
        try:
            await deps.notifier.post_brief(BriefCard(snapshot=snapshot, report=report, shadow=True))
        except NotifierUnavailable as error:
            log.warning("shadow brief not posted: %s", error)
        return ReviewResult(REASON_SHADOW_BRIEF, cycle_id, briefed=True)

    token = deps.token()
    with_token = report.with_approval_token_hash(hash_approval_token(token))
    repo.save_interrogation(with_token)
    repo.transition(
        cycle_id,
        from_state=BotState.INTERROGATING,
        to_state=BotState.AWAITING_APPROVAL,
        reason=REASON_BRIEF_POSTED,
        payload_json="{}",
        at_utc=now,
    )
    try:
        ref = await deps.notifier.post_brief(
            BriefCard(snapshot=snapshot, report=with_token, shadow=False, approval_token=token)
        )
    except NotifierUnavailable as error:
        log.warning("brief not posted: %s", error)
        await end_cycle(
            deps,
            cycle_id,
            from_state=BotState.AWAITING_APPROVAL,
            reason="DISCORD_UNAVAILABLE",
            outcome=OutcomeClass.WAIT,
        )
        return ReviewResult("DISCORD_UNAVAILABLE", cycle_id)
    assert with_token.approval_token_hash is not None
    repo.save_approval_request(
        ApprovalRecord(
            cycle_id=cycle_id,
            token_hash=with_token.approval_token_hash,
            brief_hash=with_token.brief_hash(),
            message=ref,
            approve_by_utc=with_token.approve_by_utc,
        )
    )
    channel = "API" if cycle.exec_channel is ExecChannel.API else "manual"
    log.info("brief posted for cycle %s (%s channel)", cycle_id, channel)
    return ReviewResult(REASON_BRIEF_POSTED, cycle_id, briefed=True)
