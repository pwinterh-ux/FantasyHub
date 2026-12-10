"""Identify actual issuer accounts and derive movement from existing issuer evidence."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta, timezone
from decimal import Decimal

from sqlalchemy import exists, update
from sqlalchemy.orm import aliased, joinedload

from app import db
from ..models import (
    CardTransaction, ConfirmedRewardTransfer, HouseholdCard, ObservedReward, RewardAccount, RewardAccountLink,
    RewardActivityCoverage,
    RewardBalance, RewardMatch, utcnow,
)
from ..validation import InputError, REWARD_TRANSACTION_KINDS, clean_text

SCOPES = {"posted", "available"}
ZERO = Decimal("0.00")
DAY = timedelta(days=1)


def lock_account(account_id):
    db.session.execute(update(RewardAccount).where(RewardAccount.id == account_id)
                       .values(owner_id=RewardAccount.owner_id))


def account_for_card(card, *, lock=False):
    link = db.session.get(RewardAccountLink, card.id)
    account_id = link.account_id if link else card.reward_account_id
    if lock:
        lock_account(account_id)
    account = RewardAccount.query.filter_by(id=account_id, household_id=card.household_id,
                                           owner_id=card.owner_id, program_id=card.product.program_id).first()
    if not account:
        raise InputError("The rewards account must belong to this household, card owner and rewards program.")
    return account


def effective_account_id():
    return db.func.coalesce(RewardAccountLink.account_id, HouseholdCard.reward_account_id)


def cards_feeding(account):
    return HouseholdCard.query.outerjoin(RewardAccountLink, RewardAccountLink.card_id == HouseholdCard.id).filter(
        HouseholdCard.household_id == account.household_id, HouseholdCard.owner_id == account.owner_id,
        effective_account_id() == account.id,
    )


def share_account(card, destination, actor_id):
    """Assign a card with no rewards history to another card's actual issuer account."""
    source = account_for_card(card)
    if (destination.household_id, destination.owner_id, destination.program_id) != (
            source.household_id, source.owner_id, source.program_id):
        raise InputError("Shared accounts require the same household, owner and rewards program.")
    for account_id in sorted({source.id, destination.id}):
        lock_account(account_id)
    if source.id == destination.id:
        return
    if (card.reward_account_id != source.id or cards_feeding(source).count() != 1
            or source.balance is not None or RewardBalance.query.filter_by(account_id=source.id).first()
            or RewardActivityCoverage.query.filter_by(account_id=source.id).first()
            or ObservedReward.query.filter_by(card_id=card.id).first()):
        raise InputError("This card already has rewards history or a shared account assignment.")
    if not cards_feeding(destination).first():
        raise InputError("Choose a rewards account already assigned to a card.")
    db.session.add(RewardAccountLink(card_id=card.id, account_id=destination.id, created_by=actor_id))


def record_balance(account, balance, observed_on, scope, actor_id, *, observed_at=None, day_end=False,
                   checkpoint=False, source="issuer_manual", notes=None, supersedes=None):
    if scope not in SCOPES and (scope, source) not in {("unspecified", "legacy_saved"), ("pending", "connect_json")}:
        raise InputError("Choose a posted or available balance.")
    if checkpoint and source != "issuer_manual":
        raise InputError("Record an issuer observation to set a verified checkpoint.")
    if observed_at is not None:
        if observed_at.tzinfo is None:
            raise InputError("Include the UTC offset for the observation time.")
        if observed_at.date() != observed_on or day_end:
            raise InputError("Use the observation's local date and choose either an observation time or end of day.")
        observed_at = observed_at.astimezone(timezone.utc).replace(tzinfo=None)
    notes = clean_text(notes, "Balance notes", 255, required=False, airline_ticket=True) or None
    lock_account(account.id)
    if supersedes is not None:
        if supersedes.account_id != account.id or supersedes.scope != scope:
            raise InputError("Choose a balance for this rewards account and scope.")
        if RewardBalance.query.filter_by(supersedes_id=supersedes.id).first():
            raise InputError("This balance has already been superseded.")
    entry = RewardBalance(
        household_id=account.household_id, account_id=account.id, program_id=account.program_id,
        unit=account.program.unit, balance=balance, observed_on=observed_on, observed_at=observed_at, day_end=day_end,
        scope=scope, checkpoint=checkpoint, source=source, notes=notes, created_by=actor_id,
        supersedes_id=supersedes.id if supersedes else None,
    )
    db.session.add(entry)
    db.session.flush()
    return entry


def active_balance(balance):
    newer = aliased(RewardBalance)
    return ~exists().where(newer.supersedes_id == balance.id)


def balance_order(balance):
    return (balance.observed_on.desc(), balance.day_end.desc(), balance.observed_at.desc(), balance.id.desc())


def balance_history(account, *, scope=None, active_only=False):
    balances = RewardBalance.query.filter_by(account_id=account.id, household_id=account.household_id)
    if scope:
        balances = balances.filter_by(scope=scope)
    if active_only:
        balances = balances.filter(active_balance(RewardBalance))
    return balances.order_by(*balance_order(RewardBalance))


def latest_balance(account, scope=None):
    query = balance_history(account, scope=scope, active_only=True)
    return (query if scope else query.filter(RewardBalance.scope != "pending")).first()


def attest_coverage(account, start, end, scope, actor_id):
    if start > end or scope not in SCOPES:
        raise InputError("Choose a valid activity coverage range and scope.")
    lock_account(account.id)
    existing = RewardActivityCoverage.query.filter_by(account_id=account.id, starts_on=start, ends_on=end,
                                                       scope=scope).first()
    if existing:
        if existing.revoked_at:
            raise InputError("This attestation was revoked. Use a corrected coverage range.")
        return existing
    coverage = RewardActivityCoverage(account_id=account.id, starts_on=start, ends_on=end, scope=scope,
                                      created_by=actor_id)
    db.session.add(coverage)
    db.session.flush()
    return coverage


def revoke_coverage(account, coverage, actor_id):
    lock_account(account.id)
    if coverage.account_id != account.id:
        raise InputError("Choose an attestation for this account.")
    if not coverage.revoked_at:
        coverage.revoked_at, coverage.revoked_by = utcnow(), actor_id


def coverage_gaps(account, start, end, scope):
    intervals = RewardActivityCoverage.query.filter(
        RewardActivityCoverage.account_id == account.id, RewardActivityCoverage.revoked_at.is_(None),
        RewardActivityCoverage.scope.in_({"posted", "available"} if scope == "posted" else {"available"}),
        RewardActivityCoverage.starts_on <= end, RewardActivityCoverage.ends_on >= start,
    ).order_by(RewardActivityCoverage.starts_on)
    gaps = []
    cursor = start
    for interval in intervals:
        if interval.starts_on > cursor:
            gaps.append((cursor, interval.starts_on - DAY))
        cursor = max(cursor, interval.ends_on + DAY)
    if cursor <= end:
        gaps.append((cursor, end))
    return tuple(gaps)


def movement_kind(evidence):
    if evidence.kind == "transfer":
        if evidence.points > ZERO:
            return "internal_in"
        if evidence.points < ZERO:
            return "internal_out"
    return evidence.kind


@dataclass(frozen=True)
class MovementEntry:
    evidence_id: int
    card_id: int
    on: date
    kind: str
    points: Decimal
    posting_status: str
    transaction_id: int | None


@dataclass(frozen=True)
class AccountMovement:
    breakdown: dict[str, Decimal]
    entries: tuple[MovementEntry, ...]
    coverage_gaps: tuple[tuple[date, date], ...]
    warnings: tuple[str, ...]
    pending_ids: tuple[int, ...]
    excluded_ids: tuple[int, ...]

    @property
    def total(self):
        return sum(self.breakdown.values(), ZERO)


def account_movement(account, start, end, scope, *, opening_day_end=None, closing_day_end=None):
    """Use each issuer evidence row once. Date-only boundary rows require ordering review."""
    if start > end or scope not in SCOPES:
        raise InputError("Choose a valid rewards activity range and scope.")
    rows = ObservedReward.query.filter(
        ObservedReward.reward_account_id == account.id, ObservedReward.withdrawn_at.is_(None),
        ObservedReward.activity_date.between(start, end),
    ).options(joinedload(ObservedReward.match)).order_by(ObservedReward.activity_date, ObservedReward.id).all()
    pending_ids, excluded_ids, entries, warnings = [], [], [], set()
    breakdown = defaultdict(lambda: ZERO)
    account_keys = Counter(row.fingerprint for row in rows if row.kind not in REWARD_TRANSACTION_KINDS)
    posted = defaultdict(list)
    for row in rows:
        if row.posting_status == "posted":
            posted[_pending_key(row)].append(row)

    for row in rows:
        if opening_day_end and row.activity_date == start:
            continue
        if row.posting_status == "pending":
            pending_ids.append(row.id)
            if scope == "posted":
                continue
            # A changed posting date/points amount can defeat exact import identity.
            # Hold the pending observation for review instead of counting both.
            if any(0 <= (other.activity_date - row.activity_date).days <= 7
                   for other in posted[_pending_key(row)]):
                warnings.add("possible_pending_transition")
                excluded_ids.append(row.id)
                continue
        elif row.posting_status == "unknown":
            warnings.add("unknown_posting_status")
            excluded_ids.append(row.id)
            continue
        if ((row.activity_date == start and opening_day_end is False)
                or (row.activity_date == end and closing_day_end is False)):
            warnings.add("ambiguous_activity_ordering")
            excluded_ids.append(row.id)
            continue
        if row.kind not in REWARD_TRANSACTION_KINDS and account_keys[row.fingerprint] > 1:
            if row.duplicate_review != "confirmed":
                warnings.add("ambiguous_duplicate_activity")
                excluded_ids.append(row.id)
                continue
        kind = movement_kind(row)
        if kind == "unclassified":
            warnings.add("unclassified_account_activity")
        breakdown[kind] += row.points
        entries.append(MovementEntry(row.id, row.card_id, row.activity_date, kind, row.points,
                                     row.posting_status, row.match.transaction_id if row.match else None))

    return AccountMovement(dict(breakdown), tuple(entries),
                           coverage_gaps(account, start + DAY if opening_day_end else start, end, scope),
                           tuple(sorted(warnings)), tuple(pending_ids), tuple(excluded_ids))


def _pending_key(row):
    return row.card_id, row.kind, row.merchant


@dataclass(frozen=True)
class BalanceResult:
    status: str
    opening_id: int | None = None
    closing_id: int | None = None
    calculated: Decimal | None = None
    issuer_closing: Decimal | None = None
    variance: Decimal | None = None
    movement: AccountMovement | None = None
    estimated_transactions: tuple[int, ...] = ()
    estimated_earnings: Decimal = ZERO


def reconcile_balance(account, opening, closing, tolerance=ZERO):
    if opening is None or not opening.checkpoint:
        return BalanceResult("missing_opening_balance")
    if closing is None:
        return BalanceResult("missing_closing_balance", opening_id=opening.id)
    if (opening.account_id != account.id or closing.account_id != account.id
            or opening.program_id != account.program_id or closing.program_id != account.program_id
            or opening.unit != closing.unit or opening.scope != closing.scope or opening.scope not in SCOPES):
        raise InputError("Choose compatible balances for the same rewards account, program and scope.")
    active = balance_history(account, scope=opening.scope, active_only=True)
    if active.filter(RewardBalance.id.in_((opening.id, closing.id))).count() != len({opening.id, closing.id}):
        raise InputError("Choose active reward balance observations.")
    if opening.observed_on > closing.observed_on or opening.id == closing.id:
        raise InputError("Choose an opening observation before the closing observation.")
    if opening.observed_on == closing.observed_on:
        if opening.day_end or (opening.observed_at and closing.observed_at and opening.observed_at >= closing.observed_at):
            raise InputError("Choose an opening observation before the closing observation.")

    movement = account_movement(account, opening.observed_on, closing.observed_on, opening.scope,
                                opening_day_end=opening.day_end, closing_day_end=closing.day_end)
    calculated = opening.balance + movement.total
    variance = closing.balance - calculated
    if "ambiguous_activity_ordering" in movement.warnings or opening.observed_on == closing.observed_on:
        status = "ambiguous_activity_ordering"
    elif movement.coverage_gaps or movement.warnings:
        status = "incomplete_activity_coverage"
    elif opening.scope == "available" and movement.pending_ids:
        status = "pending_activity_present"
    elif variance == ZERO:
        status = "reconciled"
    else:
        status = "within_tolerance" if abs(variance) <= tolerance else "unexplained_variance"
    return BalanceResult(status, opening.id, closing.id, calculated, closing.balance, variance, movement)


def estimate_balance(account, opening, through):
    if opening is None or not opening.checkpoint:
        return BalanceResult("missing_opening_balance")
    if (opening.account_id != account.id or opening.scope not in SCOPES
            or not balance_history(account, active_only=True).filter_by(id=opening.id).count()):
        raise InputError("Choose an active checkpoint for this account.")
    movement = account_movement(account, opening.observed_on, through, opening.scope,
                                opening_day_end=opening.day_end, closing_day_end=True)
    cards = cards_feeding(account).with_entities(HouseholdCard.id)
    # An unmatched issuer row could be the same earning as an unmatched transaction.
    # Hold estimates on dates near such rows until matching coverage improves.
    unmatched = ObservedReward.query.filter(
        ObservedReward.reward_account_id == account.id, ObservedReward.kind.in_(REWARD_TRANSACTION_KINDS),
        ObservedReward.withdrawn_at.is_(None), ~ObservedReward.match.has(),
        ObservedReward.activity_date.between(opening.observed_on - DAY * 7, through + DAY * 7),
    ).all()
    potential_duplicates = {(row.card_id, row.activity_date + offset * DAY)
                            for row in unmatched for offset in range(-7, 8)}
    transactions = CardTransaction.query.filter(
        CardTransaction.card_id.in_(cards.statement), CardTransaction.kind.in_(REWARD_TRANSACTION_KINDS),
        CardTransaction.post_date > opening.observed_on, CardTransaction.post_date <= through,
        ~CardTransaction.match.has(RewardMatch.evidence.has(ObservedReward.withdrawn_at.is_(None))),
    ).options(joinedload(CardTransaction.calculation))
    included = [txn for txn in transactions if txn.calculation and
                (txn.card_id, txn.post_date) not in potential_duplicates
                and (txn.card_id, txn.transaction_date) not in potential_duplicates]
    estimate = sum((txn.calculation.total for txn in included), ZERO)
    return BalanceResult("estimated", opening_id=opening.id, calculated=opening.balance + movement.total + estimate,
                         movement=movement, estimated_transactions=tuple(txn.id for txn in included),
                         estimated_earnings=estimate)


@dataclass(frozen=True)
class TransferCandidate:
    outgoing_id: int
    incoming_id: int
    source_account_id: int
    destination_account_id: int
    program_id: int
    points: Decimal
    date_difference: int
    status: str = "unconfirmed"


def transfer_candidates(household_id, start, end, *, proximity=3):
    if start > end or not 0 <= proximity <= 30:
        raise InputError("Choose a valid transfer range and a date proximity from zero to 30 days.")
    accounts = {account.id: account for account in RewardAccount.query.filter_by(household_id=household_id)}
    rows = ObservedReward.query.filter(
        ObservedReward.reward_account_id.in_(accounts), ObservedReward.kind == "transfer",
        ObservedReward.activity_date.between(start, end), ObservedReward.withdrawn_at.is_(None),
        ObservedReward.posting_status != "pending",
    ).order_by(ObservedReward.activity_date, ObservedReward.id).all()
    incoming = defaultdict(list)
    for row in rows:
        if row.points > ZERO:
            incoming[accounts[row.reward_account_id].program_id, row.points].append(row)
    confirmed = list(ConfirmedRewardTransfer.query.filter_by(household_id=household_id))
    by_outgoing = {pair.outgoing_id: pair.incoming_id for pair in confirmed}
    by_incoming = {pair.incoming_id: pair.outgoing_id for pair in confirmed}
    results = []
    for row in rows:
        if row.points >= ZERO:
            continue
        program = accounts[row.reward_account_id].program_id
        for other in incoming[program, -row.points]:
            gap = abs((row.activity_date - other.activity_date).days)
            if gap > proximity or row.reward_account_id == other.reward_account_id:
                continue
            if row.id in by_outgoing or other.id in by_incoming:
                if by_outgoing.get(row.id) != other.id:
                    continue
                state = "confirmed"
            else:
                state = "unconfirmed"
            results.append(TransferCandidate(row.id, other.id, row.reward_account_id, other.reward_account_id,
                                             program, other.points, gap, state))
    return results


def confirm_transfer(household_id, outgoing, incoming, actor_id, notes):
    for account_id in sorted({outgoing.reward_account_id, incoming.reward_account_id}):
        lock_account(account_id)
    for evidence in (outgoing, incoming):
        db.session.refresh(evidence, with_for_update=True)
    start, end = sorted((outgoing.activity_date, incoming.activity_date))
    if any(row.withdrawn_at or row.posting_status != "posted" or row.kind != "transfer"
           or row.duplicate_review == "required" for row in (outgoing, incoming)):
        raise InputError("Confirm posted, unambiguous issuer evidence for both sides of the transfer.")
    match = next((candidate for candidate in transfer_candidates(household_id, start, end)
                  if (candidate.outgoing_id, candidate.incoming_id) == (outgoing.id, incoming.id)), None)
    if not match:
        raise InputError("Choose a current internal transfer candidate for distinct accounts in the same program.")
    if match.status == "confirmed":
        return ConfirmedRewardTransfer.query.filter_by(household_id=household_id, outgoing_id=outgoing.id,
                                                      incoming_id=incoming.id).one()
    review = ConfirmedRewardTransfer(
        household_id=household_id, outgoing_id=outgoing.id, incoming_id=incoming.id, confirmed_by=actor_id,
        notes=clean_text(notes, "Transfer confirmation notes", 255, airline_ticket=True),
    )
    db.session.add(review)
    db.session.flush()
    return review


def portfolio(household_id, scope, *, interval=None):
    if scope not in SCOPES:
        raise InputError("Choose a posted or available balance scope.")
    if interval and interval[0] > interval[1]:
        raise InputError("Choose a valid portfolio movement range.")
    accounts = RewardAccount.query.filter_by(household_id=household_id).order_by(RewardAccount.id)
    programs = {}
    for account in accounts:
        card_ids = [card.id for card in cards_feeding(account)]
        if not card_ids:
            continue
        program = programs.setdefault(account.program_id, {
            "program": account.program.code, "unit": account.program.unit, "accounts": [],
            "observed_total": ZERO, "missing_balances": 0,
        })
        balance = latest_balance(account, scope)
        program["accounts"].append({"account_id": account.id, "card_ids": card_ids, "balance": balance})
        if interval:
            movement = account_movement(account, *interval, scope)
            program["accounts"][-1]["movement"] = {
                "breakdown": movement.breakdown, "coverage_gaps": movement.coverage_gaps,
                "warnings": movement.warnings, "pending_ids": movement.pending_ids,
            }
            posted_earnings = sum((entry.points for entry in movement.entries
                                   if entry.kind in REWARD_TRANSACTION_KINDS and entry.posting_status == "posted"), ZERO)
            program["observed_net_purchase_rewards"] = program.get("observed_net_purchase_rewards", ZERO) + posted_earnings
        if balance:
            program["observed_total"] += balance.balance
        else:
            program["missing_balances"] += 1
    return list(programs.values())
