"""The ledger port: what Mammon remembers, and the rules the ledger itself enforces.

The SQLite adapter (phase 3) implements it. The broker stays the source of truth for
cash, positions and orders; the ledger records what the bot saw and what it decided
(plan 6.5), so any cycle can be replayed and no side effect is ever repeated.

Four refusals live at this layer, so a bug in a workflow cannot get past them:

- `create_cycle` refuses while another cycle is open (invariant I6).
- `transition` refuses when the cycle is not in the expected state, and refuses a second
  approved cycle for one session date (invariant I8).
- `save_intents` refuses unless the gates passed and a matching approval exists
  (invariant I5).
- `decide_approval` refuses to decide twice.

FROZEN after phase 1 (AGENTS.md section 6). Propose a change to the owner before editing.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol, Self, runtime_checkable

from pydantic import Field, model_validator

from mammon.domain.contracts import (
    APPROVED_STATES,
    AccountReviewSnapshot,
    AllowedTradeTicker,
    BotState,
    Contract,
    CycleId,
    ExecChannel,
    InterrogationReport,
    OrderIntent,
    OutcomeClass,
    ReasonCode,
    Sha256Hex,
    Stage,
    T1SweepAuditRecord,
    UtcDatetime,
)
from mammon.ports.broker import BrokerOrder, FeeItem
from mammon.ports.notifier import MessageRef, NoticeKind

# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


class CycleRecord(Contract):
    """One review attempt. A cycle is open until it returns to IDLE."""

    cycle_id: CycleId
    session_date_et: date  # the New York date of the session this cycle belongs to
    stage: Stage
    exec_channel: ExecChannel
    state: BotState
    outcome: ReasonCode | None = None  # why the cycle ended or halted
    outcome_class: OutcomeClass | None = None  # None when the cycle simply ran its course
    approved_at_utc: UtcDatetime | None = None  # stamped on entering an approved state
    created_at_utc: UtcDatetime
    updated_at_utc: UtcDatetime

    @model_validator(mode="after")
    def _id_carries_the_session_date(self) -> Self:
        if self.cycle_id[:8] != self.session_date_et.strftime("%Y%m%d"):
            raise ValueError(
                f"cycle_id {self.cycle_id} does not start with "
                f"its session date {self.session_date_et}"
            )
        return self

    @model_validator(mode="after")
    def _approval_and_channel_are_possible(self) -> Self:
        if self.state in APPROVED_STATES and self.approved_at_utc is None:
            raise ValueError(f"a cycle in {self.state.value} must carry approved_at_utc")
        if self.exec_channel is ExecChannel.API and not self.stage.may_place_orders:
            raise ValueError(f"the API channel is not possible at stage {self.stage.value}")
        return self

    @property
    def is_open(self) -> bool:
        return self.state is not BotState.IDLE


class TransitionRecord(Contract):
    """One row of `fsm_transitions`, written before the side effect of the new state."""

    cycle_id: CycleId
    from_state: BotState
    to_state: BotState
    reason: ReasonCode
    payload_json: str
    created_at_utc: UtcDatetime


class StoredInterrogation(Contract):
    """A report as it was saved, with the brief hash taken at that moment."""

    report: InterrogationReport
    brief_hash: Sha256Hex

    @property
    def intact(self) -> bool:
        """False when the stored report no longer produces the stored hash."""
        return self.report.brief_hash() == self.brief_hash


class ApprovalDecision(StrEnum):
    APPROVED = "APPROVED"
    ABORTED = "ABORTED"
    EXPIRED = "EXPIRED"  # approve_by passed with no answer
    SUPERSEDED = "SUPERSEDED"  # the plan changed at Approve; a new brief replaced it


class ApprovalRecord(Contract):
    """A request for approval and, later, its one decision."""

    cycle_id: CycleId
    token_hash: Sha256Hex
    brief_hash: Sha256Hex
    message: MessageRef  # the brief that carries the buttons
    approve_by_utc: UtcDatetime
    decision: ApprovalDecision | None = None
    approver_id: int | None = Field(default=None, gt=0)  # the Discord user who decided
    decided_at_utc: UtcDatetime | None = None

    @model_validator(mode="after")
    def _decision_fields_agree(self) -> Self:
        if (self.decision is None) != (self.decided_at_utc is None):
            raise ValueError("decision and decided_at_utc are set together or not at all")
        by_a_person = self.decision in (ApprovalDecision.APPROVED, ApprovalDecision.ABORTED)
        if by_a_person != (self.approver_id is not None):
            raise ValueError("approver_id is set exactly when a person approved or aborted")
        return self


class IntentStatus(StrEnum):
    """Progress of one leg after approval. The intent itself never changes."""

    PENDING = "PENDING"  # stored; nothing has happened yet
    SUBMITTED = "SUBMITTED"  # API channel: the broker accepted the order
    HANDED_TO_CARD = "HANDED_TO_CARD"  # API channel refused; the leg moved to a manual card
    MATCHED = "MATCHED"  # a fill was found and is close to the target
    DEVIATION = "DEVIATION"  # a fill was found but differs from the target
    MISSING = "MISSING"  # no fill was found by the deadline
    REJECTED = "REJECTED"  # API channel: the broker refused the order
    UNKNOWN = "UNKNOWN"  # API channel: the order's fate could not be confirmed


class TrackedIntent(Contract):
    intent: OrderIntent
    status: IntentStatus
    updated_at_utc: UtcDatetime


class OrderSource(StrEnum):
    """How an order reached the broker."""

    API = "API"  # placed by the bot
    MANUAL = "MANUAL"  # placed by the owner in the app


class RecordedOrder(Contract):
    """A broker order that was matched to a cycle."""

    cycle_id: CycleId
    source: OrderSource
    order: BrokerOrder
    seen_at_utc: UtcDatetime


class OrderCardRecord(Contract):
    """The posted order card of a cycle and the broker orders that already existed then.

    Order times carry no time zone (finding F7), so "placed after the card" is decided by
    order id: an order whose id is in `baseline_order_ids` was there before. Both facts
    must survive a restart, so they live in the ledger.
    """

    cycle_id: CycleId
    message: MessageRef
    baseline_order_ids: tuple[str, ...]
    posted_at_utc: UtcDatetime


class FeeAudit(Contract):
    """Estimated against actual fees for one order (amendment A12)."""

    cycle_id: CycleId
    order_id: str = Field(min_length=1)
    estimated_usd: Decimal = Field(ge=0)
    actual_usd: Decimal = Field(ge=0)
    items: tuple[FeeItem, ...]
    within_tolerance: bool
    audited_at_utc: UtcDatetime

    @property
    def difference_usd(self) -> Decimal:
        """Actual minus estimate. Negative means the broker charged less than expected."""
        return self.actual_usd - self.estimated_usd


class AlertRecord(Contract):
    """One alert key and how often it fired, for de-duplication (plan 6.16)."""

    key: str = Field(min_length=1)
    kind: NoticeKind
    first_sent_utc: UtcDatetime
    last_sent_utc: UtcDatetime
    count: int = Field(ge=1)
    resolved_at_utc: UtcDatetime | None = None


# Keys of the small facts kept in the `kv` table (plan 6.5).
FACT_FRACTIONAL_API: Final = "fractional_api"  # unknown, true or false (plan 6.2)
FACT_API_QTY_DECIMALS: Final = "api_qty_decimals"  # 3 or 4, learned by the canary
FACT_PAUSED: Final = "paused"  # true while `/mammon pause` is in effect


# ---------------------------------------------------------------------------
# The port
# ---------------------------------------------------------------------------


@runtime_checkable
class RepoPort(Protocol):
    """Every write is committed before the method returns."""

    # --- cycles and the state machine ---

    def create_cycle(self, cycle: CycleRecord) -> None:
        """Insert a new cycle in state REVIEWING, with its first transition row.

        Refuses a record in any other state: a cycle earns its later states only
        through `transition`, which is where the approval rules are enforced.

        Raises CycleAlreadyOpen while any other cycle is open, including a halted one.
        """
        ...

    def get_cycle(self, cycle_id: str) -> CycleRecord | None: ...

    def open_cycle(self) -> CycleRecord | None:
        """The one cycle that has not returned to IDLE, if there is one."""
        ...

    def cycles_for_session(self, session_date_et: date) -> Sequence[CycleRecord]:
        """Every cycle of one session date, oldest first. Gate G7 counts briefs from this."""
        ...

    def transition(
        self,
        cycle_id: str,
        *,
        from_state: BotState,
        to_state: BotState,
        reason: str,
        payload_json: str,
        at_utc: datetime,
        outcome_class: OutcomeClass | None = None,
    ) -> CycleRecord:
        """Move a cycle to a new state and return the updated record.

        In one transaction: check the cycle is in `from_state` (else StaleState), write
        the transition row, update the state. The caller performs the side effect of the
        new state only after this returns (spec 3.1).

        Entering an approved state stamps `approved_at_utc`, and raises
        DuplicateApprovedCycle if another cycle of the same session date has one.
        Entering IDLE or a halt records `reason` and `outcome_class` as the outcome.
        """
        ...

    def transitions(self, cycle_id: str) -> Sequence[TransitionRecord]:
        """The transition rows of one cycle, oldest first."""
        ...

    # --- what the bot saw and decided ---

    def save_snapshot(self, snapshot: AccountReviewSnapshot) -> None: ...

    def get_snapshot(self, cycle_id: str) -> AccountReviewSnapshot | None: ...

    def save_interrogation(self, report: InterrogationReport) -> None:
        """Store the report with its brief hash. Saving again replaces both."""
        ...

    def get_interrogation(self, cycle_id: str) -> StoredInterrogation | None: ...

    # --- approval ---

    def save_approval_request(self, approval: ApprovalRecord) -> None:
        """Store an undecided request. One per cycle."""
        ...

    def get_approval(self, cycle_id: str) -> ApprovalRecord | None: ...

    def decide_approval(
        self,
        cycle_id: str,
        *,
        decision: ApprovalDecision,
        approver_id: int | None,
        at_utc: datetime,
    ) -> ApprovalRecord:
        """Record the one decision. Raises AlreadyDecided on a second attempt."""
        ...

    # --- order intents and the orders seen at the broker ---

    def save_intents(self, intents: Sequence[OrderIntent], at_utc: datetime) -> None:
        """Store the intents of one cycle, each with status PENDING.

        Raises MissingApproval unless all of this holds: the stored report passed every
        gate and is intact, the approval's decision is APPROVED, its brief hash equals
        the stored one, and every intent carries that same brief hash and matches a leg
        of the report.
        """
        ...

    def intents(self, cycle_id: str) -> Sequence[TrackedIntent]:
        """The intents of one cycle with their current status, in leg order."""
        ...

    def set_intent_status(
        self, cycle_id: str, code: AllowedTradeTicker, status: IntentStatus, at_utc: datetime
    ) -> None: ...

    def record_order(
        self, cycle_id: str, order: BrokerOrder, source: OrderSource, at_utc: datetime
    ) -> None:
        """Insert or refresh a broker order matched to a cycle, keyed by its order id."""
        ...

    def recorded_orders(self, cycle_id: str) -> Sequence[RecordedOrder]: ...

    def save_order_card(self, card: OrderCardRecord) -> None:
        """Store where the order card was posted and which orders existed before it."""
        ...

    def get_order_card(self, cycle_id: str) -> OrderCardRecord | None: ...

    # --- fees and settlement ---

    def save_fee_audit(self, audit: FeeAudit) -> None: ...

    def fee_audits(self, cycle_id: str) -> Sequence[FeeAudit]: ...

    def latest_fee_audits(self, cycles: int) -> Sequence[FeeAudit]:
        """The audits of the most recent `cycles` cycles that have any, newest cycle first."""
        ...

    def save_t1_audit(self, record: T1SweepAuditRecord) -> None: ...

    def t1_audits(self, cycle_id: str) -> Sequence[T1SweepAuditRecord]:
        """The settlement checks of one cycle, oldest first."""
        ...

    # --- small facts: capabilities and the pause flag ---

    def get_fact(self, key: str) -> str | None: ...

    def set_fact(self, key: str, value: str, at_utc: datetime) -> None: ...

    # --- alert de-duplication ---

    def get_alert(self, key: str) -> AlertRecord | None: ...

    def note_alert(self, key: str, kind: NoticeKind, at_utc: datetime) -> AlertRecord:
        """Count one more firing of an alert key and return the updated record."""
        ...

    def resolve_alert(self, key: str, at_utc: datetime) -> None: ...
