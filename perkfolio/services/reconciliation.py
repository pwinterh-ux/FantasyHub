"""Match individual rewards and compare statement evidence separately."""
import csv
import io
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy.orm import joinedload, selectinload

from app import db
from ..models import (
    CardTransaction, ObservedReward, ReconciliationBucket, ReconciliationCycle, ReviewItem,
    RewardCalculation, RewardMatch, utcnow,
)
from ..validation import InputError, RATE, clean_text, decimal_input, fingerprint, iso_date, normalize_merchant
from .imports import cycle_close

DATE_TOLERANCE = 2
ZERO = Decimal("0.00")
BUCKETS = {"total": "Total", "base": "Base earnings", "category": "Category bonuses", "other": "Other bonuses"}
EVIDENCE_KINDS = {"purchase": "Purchase", "refund": "Refund reversal", "transfer": "Account transfer",
                  "adjustment": "Account adjustment"}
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
    "transaction_date": "Exact transaction date", "post_date": "Exact post date",
    "date_tolerance": "Date within two days", "manual": "Manually confirmed",
}


def parse_evidence(text):
    """Parse structured manual rows; the submitted text is never persisted."""
    if len(text) > 32_000:
        raise InputError("Enter up to 100 evidence rows at a time.")
    try:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        rows = []
        for number, cells in enumerate(reader, 1):
            if not cells or not any(cell.strip() for cell in cells):
                continue
            try:
                if len(rows) >= 100 or len(cells) != 6:
                    raise InputError("Use six columns per row and enter up to 100 rows.")
                date_text, description, kind, amount, points, multiplier = (cell.strip() for cell in cells)
                activity_date = iso_date(date_text, "activity date")
                description = clean_text(description, "Description", 255)
                merchant = normalize_merchant(description)
                if not merchant or len(merchant) > 255:
                    raise InputError("Enter a recognizable description.")
                if merchant == "COMBINE POINTS":
                    kind = "transfer"
                if kind not in EVIDENCE_KINDS:
                    raise InputError("Choose purchase, refund, transfer or adjustment.")
                amount = abs(decimal_input(amount, "purchase amount")) if amount else None
                points = decimal_input(points, "observed points")
                multiplier = decimal_input(multiplier, "reported multiplier", RATE) if multiplier else None
                if kind in {"transfer", "adjustment"} and (amount is not None or multiplier is not None):
                    raise InputError("Leave amount and multiplier empty for account activity.")
                if (kind == "purchase" and points < 0) or (kind == "refund" and points > 0):
                    raise InputError("Purchase points must be positive and refund points negative, or zero.")
                if multiplier is not None and not ZERO <= multiplier <= Decimal("100"):
                    raise InputError("The reported multiplier must be between 0 and 100.")
            except InputError as exc:
                raise InputError(f"Evidence row {number}. {exc}") from None
            rows.append(dict(activity_date=activity_date, description=description, merchant=merchant, kind=kind,
                             amount=amount, points=points, multiplier=multiplier))
    except csv.Error:
        raise InputError("Enter properly quoted comma-separated evidence rows.") from None
    if not rows:
        raise InputError("Enter at least one evidence row.")
    return rows


def add_evidence(card, actor_id, rows):
    occurrences = Counter()
    existing = {(row.fingerprint, row.occurrence) for row in ObservedReward.query.filter_by(card_id=card.id)}
    added = 0
    for row in rows:
        key = fingerprint(*(str(row[field]) for field in ("activity_date", "merchant", "kind", "amount", "points",
                                                          "multiplier")))
        occurrences[key] += 1
        if (key, occurrences[key]) in existing:
            continue
        db.session.add(ObservedReward(card_id=card.id, reward_account_id=card.reward_account_id,
                                      entered_by=actor_id, fingerprint=key, occurrence=occurrences[key],
                                      source="manual_issuer_evidence", **row))
        added += 1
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
    if (evidence.card_id != transaction.card_id or evidence.kind not in {"purchase", "refund"}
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


def reconcile_matches(card, tolerance):
    observed = ObservedReward.query.filter_by(card_id=card.id, withdrawn_at=None).options(
        joinedload(ObservedReward.match)).order_by(ObservedReward.id).all()
    transactions = CardTransaction.query.filter_by(card_id=card.id).options(
        joinedload(CardTransaction.calculation), joinedload(CardTransaction.match)).all()
    candidates = defaultdict(list)
    reviews = {}
    for transaction in transactions:
        if transaction.kind in {"purchase", "refund"}:
            candidates[(transaction.kind, transaction.merchant, abs(transaction.original_amount))].append(transaction)
        if transaction.calculation.confidence == "needs_review":
            reviews[f"match:rule:{transaction.id}"] = ("missing_rule", "No effective base rule covers this transaction.")

    proposals = {}
    claims = Counter()
    pending = [evidence for evidence in observed if evidence.kind in {"purchase", "refund"}]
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
        proposals[evidence.id] = best
        claims.update(txn.id for txn, _ in best)

    assignments = {}
    for evidence in pending:
        reference = f"match:evidence:{evidence.id}"
        if evidence.match and evidence.match.method == "manual":
            assignments[evidence.id] = (evidence.match.transaction, "manual")
            continue
        best = proposals.get(evidence.id, [])
        if evidence.requires_manual_match:
            reviews[reference] = ("ambiguous_match", "Select the source transaction to confirm this evidence.")
        elif not best:
            reviews[reference] = ("missing_transaction", "No eligible transaction matched merchant, amount and date.")
        elif len(best) > 1 or claims[best[0][0].id] > 1:
            reviews[reference] = ("ambiguous_match", "More than one assignment fits the evidence. Confirm manually.")
            for transaction, _ in best:
                reviews[f"match:txn:{transaction.id}"] = reviews[reference]
        else:
            assignments[evidence.id] = best[0]

    replacing = []
    for evidence in pending:
        candidate = assignments.get(evidence.id)
        match = evidence.match
        if match and (not candidate or (match.transaction_id, match.method) != (candidate[0].id, candidate[1])):
            replacing.append((match.transaction, evidence))
            db.session.delete(match)
    if replacing:
        db.session.flush()
        for transaction, evidence in replacing:
            db.session.expire(transaction, ["match"])
            db.session.expire(evidence, ["match"])

    for evidence in pending:
        if evidence.id not in assignments:
            continue
        transaction, method = assignments[evidence.id]
        if not evidence.match:
            db.session.add(_match_details(evidence, transaction, method))
        if transaction.calculation.confidence == "needs_review":
            reviews[f"match:evidence:{evidence.id}"] = reviews[f"match:rule:{transaction.id}"]
        elif abs(evidence.points - transaction.calculation.total) > tolerance:
            issue = ("refund_reversal" if evidence.kind == "refund" else "unexplained",
                     "Issuer points differ from the calculated points beyond tolerance.")
            reviews[f"match:txn:{transaction.id}"] = issue
            reviews[f"match:evidence:{evidence.id}"] = issue
    _save_reviews(card.id, reviews, "match:")


def transaction_status(transaction, cycles, reviews):
    if any(f"match:{kind}:{transaction.id}" in reviews for kind in ("txn", "rule")):
        return "needs_review"
    if transaction.match:
        return "transaction_confirmed"
    cycle = cycles.get(transaction.cycle_close)
    if transaction.kind in {"purchase", "refund"} and cycle:
        return cycle.status
    return "calculated_only"


def reconcile_cycle(card, closing_on, observed, tolerance, actor_id, cause):
    if cycle_close(closing_on, card.closing_day) != closing_on:
        raise InputError("Choose a date that is a statement close for this card.")
    cycle = ReconciliationCycle.query.filter_by(card_id=card.id, closing_on=closing_on).first()
    if cycle is None:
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
