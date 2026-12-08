"""Match individual rewards and compare statement evidence separately."""
import csv
import io
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.orm import joinedload, selectinload

from app import db
from ..models import (
    CardTransaction, ObservedReward, ReconciliationBucket, ReconciliationCycle, ReviewItem,
    RewardCalculation, RewardMatch, utcnow,
)
from ..validation import MAX_EVIDENCE_ROWS, MAX_EVIDENCE_TEXT, REWARD_TRANSACTION_KINDS
from ..validation import InputError, fingerprint, validate_reward_evidence
from .imports import cycle_close

DATE_TOLERANCE = 2
ZERO = Decimal("0.00")
BUCKETS = {"total": "Total", "base": "Base earnings", "category": "Category bonuses", "other": "Other bonuses"}
REVIEW_CAUSES = {
    "category_mismatch": "Category mismatch", "missing_transaction": "Missing transaction",
    "refund_reversal": "Refund or reversal", "spending_cap": "Spending cap",
    "statement_boundary": "Statement boundary", "bonus": "Bonus", "rounding": "Rounding",
    "ambiguous_match": "Ambiguous match", "unexplained": "Unexplained difference",
    "missing_rule": "No applicable earning rule",
}
STATUS_LABELS = {
    "transaction_confirmed": "Transaction confirmed", "statement_reconciled": "Statement reconciled",
    "calculated_only": "Calculated only", "needs_review": "Needs review",
}
MATCH_LABELS = {
    "transaction_date": "Exact transaction date match", "post_date": "Exact post date match",
    "date_tolerance": "Nearby date match", "manual": "Manually confirmed",
}


def parse_evidence(text, unit="points"):
    """Parse structured manual rows; the submitted text is never persisted."""
    if len(text) > MAX_EVIDENCE_TEXT:
        raise InputError(f"Enter up to {MAX_EVIDENCE_ROWS} evidence rows at a time.")
    try:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        rows = []
        for number, cells in enumerate(reader, 1):
            if not cells or not any(cell.strip() for cell in cells):
                continue
            try:
                if len(rows) >= MAX_EVIDENCE_ROWS or len(cells) != 6:
                    raise InputError(f"Use six columns per row and enter up to {MAX_EVIDENCE_ROWS} rows.")
                rows.append(validate_reward_evidence(*(cell.strip() for cell in cells), unit=unit))
            except InputError as exc:
                raise InputError(f"Evidence row {number}. {exc}") from None
    except csv.Error:
        raise InputError("Enter properly quoted comma-separated evidence rows.") from None
    if not rows:
        raise InputError("Enter at least one evidence row.")
    return rows


def _observed_rewards(card_id):
    return ObservedReward.query.filter_by(card_id=card_id).options(
        joinedload(ObservedReward.match)).order_by(ObservedReward.id).all()


def _evidence_entries(existing, rows):
    occurrences = Counter()
    by_key = {(row.fingerprint, row.occurrence): row for row in existing}
    entries = []
    for row in rows:
        key = fingerprint(*(str(row[field]) for field in ("activity_date", "merchant", "kind", "amount", "points",
                                                          "multiplier")))
        occurrences[key] += 1
        entry = by_key.get((key, occurrences[key]))
        entries.append(entry if entry is not None else ObservedReward(fingerprint=key, occurrence=occurrences[key], **row))
    return entries


def add_evidence(card, actor_id, rows, *, source="manual_issuer_evidence"):
    added = [entry for entry in _evidence_entries(_observed_rewards(card.id), rows) if entry.id is None]
    for entry in added:
        entry.card_id, entry.reward_account_id = card.id, card.reward_account_id
        entry.entered_by, entry.source = actor_id, source
    db.session.add_all(added)
    db.session.flush()
    return added


def _rank(evidence, transaction):
    difference = (evidence.activity_date - transaction.transaction_date).days
    post_difference = (evidence.activity_date - transaction.post_date).days
    if difference == 0:
        return 0, "transaction_date"
    if post_difference == 0:
        return 1, "post_date"
    distance = min(abs(difference), abs(post_difference))
    if distance <= DATE_TOLERANCE:
        return 1 + distance, "date_tolerance"
    return None


def _match_details(evidence, transaction, method, actor_id=None, reason=None):
    return RewardMatch(
        transaction=transaction, evidence=evidence, method=method,
        confidence="manual" if actor_id is not None else "high" if method == "transaction_date" else "medium",
        date_difference=(evidence.activity_date - transaction.transaction_date).days,
        post_date_difference=(evidence.activity_date - transaction.post_date).days,
        merchant_equal=evidence.merchant == transaction.merchant,
        amount_difference=(evidence.amount - abs(transaction.original_amount)) if evidence.amount is not None else None,
        confirmed_by=actor_id, override_reason=reason,
    )


def manual_match(evidence, transaction, actor_id, reason):
    if (evidence.card_id != transaction.card_id or evidence.kind not in REWARD_TRANSACTION_KINDS
            or evidence.kind != transaction.kind):
        raise InputError("Choose an eligible transaction of the same type on this card.")
    if transaction.match and transaction.match.evidence_id != evidence.id:
        raise InputError("This transaction already has issuer evidence. Clear its match first.")
    if evidence.match:
        old_transaction = evidence.match.transaction
        db.session.delete(evidence.match)
        db.session.flush()
        db.session.expire(old_transaction, ["match"])
        db.session.expire(evidence, ["match"])
    evidence.requires_manual_match = False
    db.session.add(_match_details(evidence, transaction, "manual", actor_id, reason))
    db.session.flush()


def _remove_match(evidence):
    transaction = evidence.match.transaction
    db.session.delete(evidence.match)
    db.session.flush()
    db.session.expire(evidence, ["match"])
    db.session.expire(transaction, ["match"])


def clear_manual_match(evidence):
    if not evidence.match:
        raise InputError("This evidence has no match to clear.")
    # A dismissed automatic assignment stays in review until the user selects a match.
    evidence.requires_manual_match = True
    _remove_match(evidence)


def withdraw_evidence(evidence, actor_id, reason):
    if evidence.match:
        _remove_match(evidence)
    evidence.withdrawn_at, evidence.withdrawn_by, evidence.withdrawal_reason = utcnow(), actor_id, reason


def active_reviews(card_id):
    return {item.reference: item for item in ReviewItem.query.filter_by(card_id=card_id, resolved_at=None)}


def _save_reviews(card_id, desired, prefix):
    existing = {row.reference: row for row in ReviewItem.query.filter(
        ReviewItem.card_id == card_id, ReviewItem.reference.startswith(prefix)).all()}
    now = utcnow()
    for reference, (cause, detail) in desired.items():
        item = existing.pop(reference, None)
        if item is None:
            item = ReviewItem(card_id=card_id, reference=reference)
            db.session.add(item)
        item.cause, item.detail, item.resolved_at = cause, detail, None
    for item in existing.values():
        if item.resolved_at is None:
            item.resolved_at = now


def _transactions(card_id):
    return CardTransaction.query.filter_by(card_id=card_id).options(
        joinedload(CardTransaction.calculation), joinedload(CardTransaction.match)).all()


@dataclass(frozen=True)
class MatchDecision:
    transaction: CardTransaction | None = None
    method: str | None = None
    issue: tuple[str, str] | None = None
    alternatives: tuple[CardTransaction, ...] = ()


_MISSING_RULE = ("missing_rule", "No effective base rule covers this transaction.")


def _comparison_issue(evidence, transaction, tolerance):
    if transaction.calculation.confidence == "needs_review":
        return _MISSING_RULE
    if abs(evidence.points - transaction.calculation.total) > tolerance:
        return ("refund_reversal" if evidence.kind == "refund" else "unexplained",
                "Issuer rewards differ from calculated rewards beyond tolerance.")
    return None


def _plan_matches(observed, transactions, tolerance):
    candidates = defaultdict(list)
    for transaction in transactions:
        if transaction.kind in REWARD_TRANSACTION_KINDS:
            candidates[(transaction.kind, transaction.merchant, abs(transaction.original_amount))].append(transaction)

    proposals = {}
    claims = Counter()
    pending = [evidence for evidence in observed
               if evidence.kind in REWARD_TRANSACTION_KINDS and evidence.withdrawn_at is None]
    for evidence in pending:
        if (evidence.match and evidence.match.method == "manual") or evidence.requires_manual_match:
            continue
        best_rank, best = None, []
        for transaction in candidates[(evidence.kind, evidence.merchant, evidence.amount)]:
            if transaction.match and transaction.match.method == "manual":
                continue
            ranked = _rank(evidence, transaction)
            if ranked is None:
                continue
            rank, method = ranked
            if best_rank is None or rank < best_rank:
                best_rank, best = rank, []
            if rank == best_rank:
                best.append((transaction, method))
        proposals[evidence] = best
        claims.update(txn.id for txn, _ in best)

    decisions = {}
    for evidence in pending:
        best = proposals.get(evidence, [])
        if evidence.match and evidence.match.method == "manual":
            transaction = evidence.match.transaction
            decisions[evidence] = MatchDecision(
                transaction, "manual", _comparison_issue(evidence, transaction, tolerance),
            )
        elif evidence.requires_manual_match:
            decisions[evidence] = MatchDecision(
                issue=("ambiguous_match", "Select the source transaction to confirm this evidence."),
            )
        elif not best:
            decisions[evidence] = MatchDecision(
                issue=("missing_transaction", "No eligible transaction matched merchant, amount and date."),
            )
        elif len(best) > 1 or claims[best[0][0].id] > 1:
            decisions[evidence] = MatchDecision(
                issue=("ambiguous_match", "More than one assignment fits the evidence. Confirm manually."),
                alternatives=tuple(transaction for transaction, _ in best),
            )
        else:
            transaction, method = best[0]
            decisions[evidence] = MatchDecision(transaction, method, _comparison_issue(evidence, transaction, tolerance))
    return decisions


def preview_evidence(card, rows, tolerance):
    observed = _observed_rewards(card.id)
    entries = _evidence_entries(observed, rows)
    decisions = _plan_matches(observed + [entry for entry in entries if entry.id is None],
                              _transactions(card.id), tolerance)
    return [(row, entry.id is not None, decisions.get(entry) if entry.id is None else None)
            for row, entry in zip(rows, entries, strict=True)]


def reconcile_matches(card, tolerance):
    transactions = _transactions(card.id)
    decisions = _plan_matches(_observed_rewards(card.id), transactions, tolerance)
    reviews = {f"match:rule:{transaction.id}": _MISSING_RULE for transaction in transactions
               if transaction.calculation.confidence == "needs_review"}
    replacing = []
    for evidence, decision in decisions.items():
        match = evidence.match
        if match and (match.transaction, match.method) != (decision.transaction, decision.method):
            replacing.append((match.transaction, evidence))
            db.session.delete(match)
    if replacing:
        db.session.flush()
        for transaction, evidence in replacing:
            db.session.expire(transaction, ["match"])
            db.session.expire(evidence, ["match"])

    for evidence, decision in decisions.items():
        if decision.transaction and not evidence.match:
            db.session.add(_match_details(evidence, decision.transaction, decision.method))
        if decision.issue:
            reviews[f"match:evidence:{evidence.id}"] = decision.issue
            for transaction in decision.alternatives:
                reviews[f"match:txn:{transaction.id}"] = decision.issue
            if decision.transaction and decision.issue != _MISSING_RULE:
                reviews[f"match:txn:{decision.transaction.id}"] = decision.issue
    _save_reviews(card.id, reviews, "match:")
    return decisions


def transaction_status(transaction, cycles, reviews):
    if any(f"match:{kind}:{transaction.id}" in reviews for kind in ("txn", "rule")):
        return "needs_review"
    if transaction.match:
        return "transaction_confirmed"
    cycle = cycles.get(transaction.cycle_close)
    if transaction.kind in REWARD_TRANSACTION_KINDS and cycle:
        return cycle.status
    return "calculated_only"


def reconcile_cycle(card, closing_on, observed, tolerance, actor_id, cause):
    cycle = ReconciliationCycle.query.filter_by(card_id=card.id, closing_on=closing_on).first()
    if cycle is None:
        recorded_close = CardTransaction.query.with_entities(CardTransaction.id).filter_by(
            card_id=card.id, cycle_close=closing_on,
        )
        if cycle_close(closing_on, card.closing_day) != closing_on and recorded_close.first() is None:
            raise InputError("Choose a date that is a statement close for this card.")
        cycle = ReconciliationCycle(card_id=card.id, closing_on=closing_on, status="needs_review")
        db.session.add(cycle)
    cycle.tolerance, cycle.entered_by = tolerance, actor_id
    cycle.updated_at = utcnow()
    _compare_cycle(card, cycle, observed, cause)
    return cycle


def refresh_cycles(card, closing_dates):
    for cycle in ReconciliationCycle.query.filter(
            ReconciliationCycle.card_id == card.id, ReconciliationCycle.closing_on.in_(closing_dates)):
        ref = f"cycle:{cycle.closing_on.isoformat()}:"
        prior = ReviewItem.query.filter(ReviewItem.card_id == card.id, ReviewItem.reference.startswith(ref),
                                       ReviewItem.resolved_at.is_(None)).first()
        _compare_cycle(card, cycle, {bucket.kind: bucket.observed for bucket in cycle.buckets},
                       prior.cause if prior else "unexplained")


def _compare_cycle(card, cycle, observed, cause):
    transactions = CardTransaction.query.filter_by(card_id=card.id, cycle_close=cycle.closing_on).options(
        joinedload(CardTransaction.calculation).selectinload(RewardCalculation.components)).all()
    expected = dict.fromkeys(BUCKETS, ZERO)
    has_calculation_gaps = False
    for transaction in transactions:
        expected["total"] += transaction.calculation.total
        has_calculation_gaps |= transaction.calculation.confidence == "needs_review"
        for component in transaction.calculation.components:
            expected[component.bucket] += component.points

    prefix = f"cycle:{cycle.closing_on.isoformat()}:"
    issues = {}
    if not transactions:
        issues[prefix + "activity"] = ("missing_transaction", "Import activity for this statement cycle.")
    elif has_calculation_gaps:
        issues[prefix + "activity"] = ("missing_rule", "At least one transaction lacks an applicable rule.")
    buckets = {bucket.kind: bucket for bucket in cycle.buckets}
    for kind, label in BUCKETS.items():
        if kind not in buckets:
            cycle.buckets.append(ReconciliationBucket(kind=kind))
            buckets[kind] = cycle.buckets[-1]
        bucket = buckets[kind]
        bucket.expected, bucket.observed = expected[kind], observed.get(kind)
        if bucket.observed is not None and abs(bucket.observed - bucket.expected) > cycle.tolerance:
            issues[prefix + kind] = (cause, f"{label} differ from the statement beyond tolerance.")
    cycle.status = "needs_review" if issues else "statement_reconciled"
    _save_reviews(card.id, issues, prefix)
