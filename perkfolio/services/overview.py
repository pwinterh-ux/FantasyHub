"""Read-only portfolio totals for an already-authorized set of household cards."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import aliased

from app import db
from ..models import (
    CardProduct, CardTransaction, HouseholdCard, ImportBatch, ObservedReward, RewardAccount, RewardAccountLink,
    RewardBalance, RewardCalculation, RewardMatch, RewardProgram,
)
from ..validation import REWARD_TRANSACTION_KINDS
from . import reward_accounts

BALANCE_MAX_AGE = 30
RECENT_LIMIT = 6


@dataclass(frozen=True)
class Balance:
    account_id: int
    amount: Decimal | None
    updated_on: date | None
    scope: str
    stale: bool
    shared: bool


@dataclass(frozen=True)
class ProgramBalances:
    program: RewardProgram
    total: Decimal | None
    accounts: tuple[tuple[HouseholdCard, Balance], ...]
    missing: int
    stale: int
    undated: int
    updated_on: date | None


@dataclass(frozen=True)
class Freshness:
    transaction_on: date | None = None
    imported_at: datetime | None = None
    rewards_on: date | None = None


@dataclass(frozen=True)
class Portfolio:
    balances: list[ProgramBalances]
    card_balances: dict[int, Balance]
    freshness: dict[int, Freshness]
    spending: Decimal | None
    purchases: int
    refunds: int
    last_transaction: date | None
    earnings: list
    unmatched: dict[int, int]
    recent: list


def current_balances(cards, today):
    """Resolve shared accounts and the latest active issuer balance in one query."""
    if not cards:
        return {}
    observed = aliased(RewardBalance)
    latest = (select(observed.id).where(
        observed.account_id == RewardAccount.id,
        observed.household_id == RewardAccount.household_id,
        observed.source != "legacy_saved",
        observed.scope != "pending",
        reward_accounts.active_balance(observed),
    ).order_by(*reward_accounts.balance_order(observed)).limit(1).correlate(RewardAccount).scalar_subquery())

    rows = db.session.execute(select(HouseholdCard.id, RewardAccount, RewardBalance)
        .select_from(HouseholdCard)
        .join(CardProduct, CardProduct.id == HouseholdCard.product_id)
        .outerjoin(RewardAccountLink, RewardAccountLink.card_id == HouseholdCard.id)
        .join(RewardAccount, and_(
            RewardAccount.id == reward_accounts.effective_account_id(),
            RewardAccount.household_id == HouseholdCard.household_id,
            RewardAccount.owner_id == HouseholdCard.owner_id,
            RewardAccount.program_id == CardProduct.program_id,
        ))
        .outerjoin(RewardBalance, RewardBalance.id == latest)
        .where(HouseholdCard.id.in_([card.id for card in cards]))).all()

    balances = {}
    card_counts = Counter(account.id for _, account, _ in rows)
    for card_id, account, observation in rows:
        amount, updated_on, scope = account.balance, account.balance_as_of, "unspecified"
        # The editable legacy fields are authoritative for legacy snapshots, including clearing or backdating them.
        if observation and (amount is None or updated_on is None or observation.observed_on >= updated_on):
            amount, updated_on, scope = observation.balance, observation.observed_on, observation.scope
        balances[card_id] = Balance(
            account.id, amount, updated_on if amount is not None else None, scope,
            amount is not None and updated_on is not None and updated_on < today - timedelta(days=BALANCE_MAX_AGE),
            card_counts[account.id] > 1,
        )
    return balances


def group_balances(cards, balances):
    by_program = defaultdict(dict)
    for card in cards:
        balance = balances.get(card.id)
        if balance is not None:
            by_program[card.product.program].setdefault(balance.account_id, (card, balance))

    programs = []
    for program, accounts in sorted(by_program.items(), key=lambda item: item[0].name):
        known = [balance for _, balance in accounts.values() if balance.amount is not None]
        dates = [balance.updated_on for balance in known if balance.updated_on is not None]
        programs.append(ProgramBalances(
            program, sum((balance.amount for balance in known), Decimal("0")) if known else None,
            tuple(accounts.values()), len(accounts) - len(known), sum(balance.stale for balance in known),
            len(known) - len(dates), max(dates, default=None),
        ))
    return programs


def card_freshness(cards):
    if not cards:
        return {}
    card_ids = [card.id for card in cards]
    transaction_dates = dict(db.session.execute(select(
        CardTransaction.card_id, func.max(CardTransaction.transaction_date),
    ).where(CardTransaction.card_id.in_(card_ids)).group_by(CardTransaction.card_id)).all())
    import_dates = dict(db.session.execute(select(
        ImportBatch.card_id, func.max(ImportBatch.confirmed_at),
    ).where(ImportBatch.card_id.in_(card_ids), ImportBatch.state == "confirmed").group_by(ImportBatch.card_id)).all())
    reward_dates = dict(db.session.execute(select(
        ObservedReward.card_id, func.max(ObservedReward.activity_date),
    ).where(ObservedReward.card_id.in_(card_ids), ObservedReward.withdrawn_at.is_(None))
        .group_by(ObservedReward.card_id)).all())

    return {card_id: Freshness(transaction_dates.get(card_id), import_dates.get(card_id), reward_dates.get(card_id))
            for card_id in card_ids}


def unmatched_evidence(cards):
    # Unmatched evidence is an action for review. It does not contribute to earned totals.
    if not cards:
        return {}
    return dict(db.session.execute(select(ObservedReward.card_id, func.count(ObservedReward.id)).where(
        ObservedReward.card_id.in_([card.id for card in cards]), ObservedReward.kind.in_(REWARD_TRANSACTION_KINDS),
        ObservedReward.withdrawn_at.is_(None), ~ObservedReward.match.has(),
    ).group_by(ObservedReward.card_id)).all())


def _purchases(card_ids):
    return select().select_from(CardTransaction).where(
        CardTransaction.card_id.in_(card_ids), CardTransaction.kind.in_(REWARD_TRANSACTION_KINDS),
    )


def _matched_purchases(query):
    return (query.outerjoin(RewardCalculation, RewardCalculation.transaction_id == CardTransaction.id)
        .outerjoin(RewardMatch, RewardMatch.transaction_id == CardTransaction.id)
        .outerjoin(ObservedReward, and_(
            ObservedReward.id == RewardMatch.evidence_id, ObservedReward.withdrawn_at.is_(None),
            ObservedReward.card_id == CardTransaction.card_id, ObservedReward.kind == CardTransaction.kind,
        )))


def _sum_when(condition, column):
    # ExactNumeric converts SQLite's scaled-integer sums back to Decimal.
    return func.sum(case((condition, column)), type_=column.type)


def build(cards, today):
    if not cards:
        return Portfolio([], {}, {}, None, 0, 0, None, [], {}, [])

    card_ids = [card.id for card in cards]
    balances = current_balances(cards, today)
    freshness = card_freshness(cards)
    start = today.replace(day=1)
    purchases = _purchases(card_ids)
    period = purchases.where(CardTransaction.transaction_date.between(start, today))

    spending, purchase_count, refund_count = db.session.execute(period.add_columns(
        func.sum(CardTransaction.original_amount, type_=CardTransaction.original_amount.type),
        func.count(case((CardTransaction.kind == "purchase", 1))),
        func.count(case((CardTransaction.kind == "refund", 1))),
    )).one()

    # A matched transaction contributes only the issuer amount. Missing matches use the existing estimate.
    earnings = db.session.execute(_matched_purchases(period)
        .join(HouseholdCard, HouseholdCard.id == CardTransaction.card_id)
        .join(CardProduct, CardProduct.id == HouseholdCard.product_id)
        .join(RewardProgram, RewardProgram.id == CardProduct.program_id)
        .add_columns(
            RewardProgram.id, RewardProgram.name, RewardProgram.unit,
            _sum_when(ObservedReward.posting_status != "pending", ObservedReward.points).label("reported"),
            _sum_when(ObservedReward.posting_status == "pending", ObservedReward.points).label("pending"),
            _sum_when(ObservedReward.id.is_(None), RewardCalculation.total).label("expected"),
        ).group_by(RewardProgram.id, RewardProgram.name, RewardProgram.unit).order_by(RewardProgram.name)).all()

    recent = db.session.execute(_matched_purchases(purchases)
        .where(CardTransaction.transaction_date <= today)
        .add_columns(CardTransaction, RewardCalculation.total.label("expected"), ObservedReward.points.label("reported"),
                     ObservedReward.posting_status)
        .order_by(CardTransaction.transaction_date.desc(), CardTransaction.id.desc()).limit(RECENT_LIMIT)).all()
    return Portfolio(
        group_balances(cards, balances), balances, freshness, -spending if spending is not None else None,
        purchase_count, refund_count, max((item.transaction_on for item in freshness.values() if item.transaction_on),
                                          default=None), earnings, unmatched_evidence(cards), recent,
    )
