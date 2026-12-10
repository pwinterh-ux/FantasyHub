"""Build the household ledger and per-program summaries from card-scoped records."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import joinedload, selectinload

from ..models import (
    CardTransaction, HouseholdCard, ImportBatch, ObservedReward, ReconciliationCycle, ReviewItem, RewardCalculation, RewardMatch,
    RewardProgram,
)
from ..validation import ACCOUNT_REWARD_KINDS, REWARD_TRANSACTION_KINDS
from . import connect_coverage, reconciliation

ACTIVITY_KINDS = {
    "rewards": "Rewards activity — purchases and refunds", "purchase": "Purchases", "refund": "Refunds/returns",
    "payment": "Payments", "fee": "Fees", "account": "Reward transfers and adjustments", "all": "All activity",
}
STATUS_LABELS = {**reconciliation.STATUS_LABELS, "account_activity": "Account activity"}


@dataclass
class ProgramSummary:
    program: RewardProgram
    expected: Decimal = Decimal("0")
    observed: Decimal | None = None
    variance: Decimal | None = None
    pending_observed: Decimal | None = None
    confirmed: int = 0
    review_count: int = 0
    rewards_count: int = 0


@dataclass(frozen=True)
class ActivityRow:
    card: HouseholdCard
    record: CardTransaction | ObservedReward
    status: str
    issuer_status: str | None = None

    @property
    def date(self):
        return self.record.activity_date if self.is_account else self.record.transaction_date

    @property
    def is_account(self):
        return isinstance(self.record, ObservedReward)


def household_activity(cards, kind, status):
    by_card = {card.id: card for card in cards}
    summaries = {card.product.program_id: ProgramSummary(card.product.program) for card in cards}
    if not cards:
        return [], []

    cycles, reviews = defaultdict(dict), defaultdict(dict)
    for cycle in ReconciliationCycle.query.filter(ReconciliationCycle.card_id.in_(by_card)):
        cycles[cycle.card_id][cycle.closing_on] = cycle
    for review in ReviewItem.query.filter(ReviewItem.card_id.in_(by_card), ReviewItem.resolved_at.is_(None)):
        reviews[review.card_id][review.reference] = review
        summaries[by_card[review.card_id].product.program_id].review_count += 1

    transactions = CardTransaction.query.filter(CardTransaction.card_id.in_(by_card)).options(
        joinedload(CardTransaction.calculation).joinedload(RewardCalculation.version),
        joinedload(CardTransaction.calculation).selectinload(RewardCalculation.components),
        joinedload(CardTransaction.match).joinedload(RewardMatch.evidence),
    )
    coverage = {}
    latest = select(func.max(ImportBatch.id)).where(
        ImportBatch.card_id.in_(by_card), ImportBatch.mapping_version == "perkfolio-connect-v1",
        ImportBatch.state == "confirmed").group_by(ImportBatch.card_id)
    for card_id, payload in ImportBatch.query.with_entities(ImportBatch.card_id, ImportBatch.preview).filter(ImportBatch.id.in_(latest)):
        if payload and "card_evidence" in payload:
            coverage[card_id] = payload["card_evidence"]["coverage"]["rewards"]
    rows = []
    for txn in transactions:
        card = by_card[txn.card_id]
        txn_status = reconciliation.transaction_status(txn, cycles[card.id], reviews[card.id])
        eligible = txn.kind in REWARD_TRANSACTION_KINDS
        if eligible:
            summary = summaries[card.product.program_id]
            summary.expected += txn.calculation.total
            summary.rewards_count += 1
            summary.confirmed += txn_status == "transaction_confirmed"
            if txn.match:
                observed = txn.match.evidence.points
                if txn.match.evidence.posting_status == "pending":
                    summary.pending_observed = (summary.pending_observed or Decimal("0")) + observed
                summary.observed = (summary.observed or Decimal("0")) + observed
                summary.variance = (summary.variance or Decimal("0")) + observed - txn.calculation.total
        if (kind in {"all", txn.kind} or (kind == "rewards" and eligible)) and (not status or status == txn_status):
            issuer_status = None
            if eligible and card.id in coverage:
                issuer_status = connect_coverage.purchase_status(txn, coverage[card.id])
                review = reviews[card.id].get(f"match:txn:{txn.id}")
                if review and review.cause in {"potential_match", "ambiguous_match"}:
                    issuer_status = "ambiguous_identity"
                issuer_status = connect_coverage.LABELS[issuer_status]
            rows.append(ActivityRow(card, txn, txn_status, issuer_status))

    if kind in {"account", "all"} and status in {"", "account_activity"}:
        account_activity = ObservedReward.query.filter(
            ObservedReward.card_id.in_(by_card),
            ObservedReward.kind.in_(ACCOUNT_REWARD_KINDS),
            ObservedReward.withdrawn_at.is_(None),
            ~ObservedReward.match.has(),
        )
        rows.extend(ActivityRow(by_card[row.card_id], row, "account_activity") for row in account_activity)

    rows.sort(key=lambda row: (row.date, row.is_account, row.record.id), reverse=True)
    return rows, sorted(summaries.values(), key=lambda summary: summary.program.name)
