"""Match individual rewards and compare statement evidence separately."""
import csv
import io
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from difflib import SequenceMatcher

from sqlalchemy.orm import joinedload, selectinload

from app import db
from ..models import (
    CardTransaction, ObservedReward, ReconciliationBucket, ReconciliationCycle, ReviewItem,
    RewardCalculation, RewardEvidenceDecision, RewardMatch, utcnow,
)
from ..validation import ACCOUNT_REWARD_KINDS, MAX_EVIDENCE_ROWS, MAX_EVIDENCE_TEXT, REWARD_TRANSACTION_KINDS
from ..validation import InputError, canonical_merchant, clean_text, fingerprint, validate_reward_evidence
from .imports import cycle_close

POTENTIAL_DATE_WINDOW = 7
POTENTIAL_MIN_AMOUNT_TOLERANCE = Decimal("1.00")
POTENTIAL_AMOUNT_RATE = Decimal("0.02")
POTENTIAL_MAX_AMOUNT_TOLERANCE = Decimal("25.00")
POTENTIAL_MIN_SIMILARITY = 0.72
POTENTIAL_MIN_TOKEN_OVERLAP = 0.50
POTENTIAL_MIN_SCORE = 55
POTENTIAL_MAX_CANDIDATES = 3
ZERO = Decimal("0.00")
BUCKETS = {"total": "Total", "base": "Base earnings", "category": "Category bonuses", "other": "Other bonuses"}
REVIEW_CAUSES = {
    "import_conflict": "Conflicting Connect observation",
    "category_mismatch": "Category mismatch", "missing_transaction": "Missing transaction",
    "refund_reversal": "Refund or reversal", "spending_cap": "Spending cap",
    "statement_boundary": "Statement boundary", "bonus": "Bonus", "rounding": "Rounding",
    "ambiguous_match": "Ambiguous exact match", "potential_match": "Potential transaction requires confirmation",
    "unexplained": "Unexplained difference",
    "missing_rule": "No applicable earning rule",
    "ambiguous_activity": "Identical account activity needs review",
    "unclassified_activity": "Unclassified account activity",
}
STATUS_LABELS = {
    "transaction_confirmed": "Transaction confirmed", "statement_reconciled": "Statement reconciled",
    "calculated_only": "Calculated only", "needs_review": "Needs review",
}
MATCH_LABELS = {
    "carrier_ticket": "Unique carrier, date and amount",
    "sequence_anchors": "Confirmed by neighboring purchases",
    "equivalent_group": "Equivalent purchase group (individual assignment unspecified)",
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
                if len(rows) >= MAX_EVIDENCE_ROWS or len(cells) not in {6, 7}:
                    raise InputError(f"Use six columns plus optional posting status, up to {MAX_EVIDENCE_ROWS} rows.")
                values = [cell.strip() for cell in cells]
                status = values.pop() if len(values) == 7 else "unknown"
                rows.append(validate_reward_evidence(*values, unit=unit, posting_status=status))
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


def _evidence_key(row):
    return fingerprint(*(str(row[field]) for field in ("activity_date", "merchant", "kind", "amount", "points",
                                                       "multiplier")))


@dataclass(frozen=True)
class EvidenceImport:
    entry: ObservedReward
    row: dict
    transition: bool
    ambiguous: bool


def _evidence_entries(existing, rows):
    by_key = {(row.fingerprint, row.occurrence): row for row in existing}
    connect_rows = defaultdict(list)
    for entry in existing:
        if entry.source == "connect_json":
            connect_rows[(entry.activity_date, canonical_merchant(entry.description), entry.kind,
                          entry.amount, entry.points, entry.occurrence)].append(entry)
    counts = Counter()
    keys = []
    for row in rows:
        key = _evidence_key(row)
        status = row["posting_status"]
        counts[key, status] += 1
        keys.append((key, counts[key, status]))
    posted = {(key, occurrence): row for (key, occurrence), row in zip(keys, rows, strict=True)
              if row["posting_status"] == "posted"}
    # Each status has its own occurrence count. A posted observation supersedes
    # the same occurrence in the pending section of a single paste.
    entries = []
    planned = {}
    for identity, row in zip(keys, rows, strict=True):
        key, occurrence = identity
        preferred = posted.get(identity, row)
        existing_entry = by_key.get(identity)
        if existing_entry is None and connect_rows:
            lookup = (row["activity_date"], canonical_merchant(row["description"]), row["kind"], row["amount"], row["points"], occurrence)
            compatible = [entry for entry in connect_rows[lookup] if entry.multiplier is None or row["multiplier"] is None or entry.multiplier == row["multiplier"]]
            if len(compatible) > 1:
                raise InputError("Several Connect observations fit this reward. Review the existing evidence on the card.")
            if compatible:
                existing_entry = compatible[0]
        transition = (existing_entry is not None and not existing_entry.withdrawn_at
                      and existing_entry.posting_status != "posted" and preferred["posting_status"] == "posted")
        ambiguous = (row["kind"] not in REWARD_TRANSACTION_KINDS
                     and max(counts[key, status] for status in ("unknown", "pending", "posted")) > 1)
        if identity not in planned:
            planned[identity] = existing_entry or ObservedReward(fingerprint=key, occurrence=occurrence, **preferred)
            entries.append(EvidenceImport(planned[identity], preferred, transition, ambiguous))
        else:
            entries.append(EvidenceImport(planned[identity], row, False, ambiguous))
    return entries


def add_evidence(card, actor_id, rows, *, source="manual_issuer_evidence", distinct_indexes=()):
    from .reward_accounts import account_for_card

    account = account_for_card(card, lock=True)
    added = []
    seen = set()
    existing = _observed_rewards(card.id)
    proposed = _evidence_entries(existing, rows)
    occurrences = Counter()
    for entry in existing + [item.entry for item in proposed]:
        occurrences[entry.fingerprint] = max(occurrences[entry.fingerprint], entry.occurrence)
    for index, item in enumerate(proposed, 1):
        entry = item.entry
        if index in distinct_indexes:
            if (entry.id is None or item.transition or entry.withdrawn_at or
                    entry.kind in REWARD_TRANSACTION_KINDS):
                raise InputError("Choose an existing account activity entry to import as distinct.")
            occurrences[entry.fingerprint] += 1
            entry.duplicate_review = "confirmed"
            entry = ObservedReward(fingerprint=entry.fingerprint, occurrence=occurrences[entry.fingerprint],
                                   duplicate_review="confirmed", **item.row)
        if entry in seen:
            continue
        seen.add(entry)
        if item.ambiguous and entry.duplicate_review != "confirmed":
            entry.duplicate_review = "required"
        if entry.id is None:
            entry.card_id, entry.reward_account_id = card.id, account.id
            entry.entered_by, entry.source = actor_id, source
            db.session.add(entry)
            added.append(entry)
        elif item.transition:
            entry.posting_status = "posted"
    db.session.flush()
    return added


def review_account_evidence(evidence, actor_id, *, kind=None, confirm_occurrence=False, notes=None):
    if evidence.kind not in ACCOUNT_REWARD_KINDS or evidence.withdrawn_at:
        raise InputError("Choose active account-level evidence.")
    before = {"kind": evidence.kind, "duplicate_review": evidence.duplicate_review}
    if kind is not None:
        if evidence.kind != "unclassified" or kind not in ACCOUNT_REWARD_KINDS - {"unclassified"}:
            raise InputError("Choose a supported classification for unclassified account activity.")
        if kind in {"redemption", "partner_transfer"} and evidence.points > ZERO:
            raise InputError("An outbound redemption requires a negative or zero issuer amount.")
        evidence.kind = kind
    if confirm_occurrence:
        equivalent = ObservedReward.query.filter(
            ObservedReward.id != evidence.id, ObservedReward.reward_account_id == evidence.reward_account_id,
            ObservedReward.fingerprint == evidence.fingerprint, ObservedReward.withdrawn_at.is_(None),
        ).first()
        if evidence.duplicate_review != "required" and equivalent is None:
            raise InputError("Choose an account activity occurrence awaiting duplicate review.")
        evidence.duplicate_review = "confirmed"
    after = {"kind": evidence.kind, "duplicate_review": evidence.duplicate_review}
    if before != after:
        db.session.add(RewardEvidenceDecision(evidence_id=evidence.id, actor_id=actor_id, before=before, after=after,
                                              notes=clean_text(notes, "Review notes", 255, airline_ticket=True)))


def _match_details(evidence, transaction, method, actor_id=None, reason=None):
    return RewardMatch(
        transaction=transaction, evidence=evidence, method=method,
        confidence="manual" if actor_id is not None else "high" if method == "transaction_date" else "medium",
        date_difference=(evidence.activity_date - transaction.transaction_date).days,
        post_date_difference=(evidence.activity_date - transaction.post_date).days if transaction.post_date else None,
        merchant_equal=canonical_merchant(evidence.description) == canonical_merchant(transaction.description),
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
class MatchCandidate:
    transaction: CardTransaction
    score: int
    similarity: int
    date_difference: int
    post_date_difference: int | None
    amount_difference: Decimal
    exact_method: str | None


@dataclass(frozen=True)
class MatchDecision:
    transaction: CardTransaction | None = None
    method: str | None = None
    issue: tuple[str, str] | None = None
    alternatives: tuple[MatchCandidate, ...] = ()


_MISSING_RULE = ("missing_rule", "No effective base rule covers this transaction.")
_CARD_RULE_CONFLICT = ("missing_rule", "Overlapping card rules prevent an expected rewards calculation.")


def _calculation_issue(transaction):
    if transaction.calculation.classification_source == "card_rule_conflict":
        return _CARD_RULE_CONFLICT
    return _MISSING_RULE


def _comparison_issue(evidence, transaction, tolerance):
    if evidence.posting_status == "pending":
        return None
    if transaction.calculation.confidence == "needs_review":
        return _calculation_issue(transaction)
    if abs(evidence.points - transaction.calculation.total) > tolerance:
        return ("refund_reversal" if evidence.kind == "refund" else "unexplained",
                "Issuer rewards differ from calculated rewards beyond tolerance.")
    return None


def _candidate_index(transactions):
    by_date = defaultdict(set)
    for transaction in transactions:
        if transaction.match is None and transaction.kind in REWARD_TRANSACTION_KINDS:
            for day in (transaction.transaction_date, transaction.post_date):
                by_date[(transaction.card_id, transaction.kind, day)].add(transaction)
    return by_date


def _rank_candidates(evidence, by_date):
    if evidence.amount is None:
        return []
    nearby = set()
    for offset in range(-POTENTIAL_DATE_WINDOW, POTENTIAL_DATE_WINDOW + 1):
        day = evidence.activity_date + timedelta(days=offset)
        nearby.update(by_date.get((evidence.card_id, evidence.kind, day), ()))

    merchant = canonical_merchant(evidence.description)
    tokens = set(merchant.split())
    amount_tolerance = min(POTENTIAL_MAX_AMOUNT_TOLERANCE,
                           max(POTENTIAL_MIN_AMOUNT_TOLERANCE, evidence.amount * POTENTIAL_AMOUNT_RATE))
    candidates = []
    for transaction in nearby:
        amount_difference = abs(evidence.amount - abs(transaction.original_amount))
        if amount_difference > amount_tolerance:
            continue

        other_merchant = canonical_merchant(transaction.description)
        date_difference = (evidence.activity_date - transaction.transaction_date).days
        post_difference = (evidence.activity_date - transaction.post_date).days if transaction.post_date else None
        days = min(abs(date_difference), abs(post_difference)) if post_difference is not None else abs(date_difference)
        if merchant == other_merchant and amount_difference == 0 and days == 0:
            method = "transaction_date" if date_difference == 0 else "post_date"
            candidates.append(MatchCandidate(transaction, 100, 100, date_difference, post_difference,
                                             amount_difference, method))
            continue

        other_tokens = set(other_merchant.split())
        overlap = len(tokens & other_tokens) / len(tokens | other_tokens) if tokens or other_tokens else 0
        similarity = SequenceMatcher(None, merchant, other_merchant, autojunk=False).ratio()
        if similarity < POTENTIAL_MIN_SIMILARITY and overlap < POTENTIAL_MIN_TOKEN_OVERLAP:
            continue

        amount_score = 1.0 if amount_difference == 0 else 0.8 - 0.65 * float(amount_difference / amount_tolerance)
        date_score = 1 - days / (POTENTIAL_DATE_WINDOW + 1)
        score = round(30 * similarity + 15 * overlap + 35 * amount_score + 20 * date_score)
        if score >= POTENTIAL_MIN_SCORE:
            candidates.append(MatchCandidate(transaction, score, round(100 * similarity), date_difference,
                                             post_difference, amount_difference, None))
    return sorted(candidates, key=lambda candidate: (-candidate.score, candidate.transaction.id))


def repeated_reward_groups(observed):
    groups = defaultdict(list)
    for row in observed:
        if (row.kind in REWARD_TRANSACTION_KINDS and not row.withdrawn_at
                and (not row.match or row.match.method == "equivalent_group")):
            groups[row.activity_date, canonical_merchant(row.description), row.kind, row.amount].append(row)
    return [rows for rows in groups.values() if len(rows) > 1]


def manual_candidates(evidence):
    return _rank_candidates(evidence, _candidate_index(_transactions(evidence.card_id)))[:POTENTIAL_MAX_CANDIDATES]


def _plan_matches(observed, transactions, tolerance, defer_ids=(), *, compare_rewards=True):
    by_date = _candidate_index(transactions)
    pending = [evidence for evidence in observed
               if evidence.kind in REWARD_TRANSACTION_KINDS and evidence.withdrawn_at is None]
    ranked = {evidence: _rank_candidates(evidence, by_date) for evidence in pending if evidence.match is None}
    exact = {evidence: [candidate for candidate in candidates if candidate.exact_method]
             for evidence, candidates in ranked.items()}
    claims = Counter(candidate.transaction.id for evidence, candidates in exact.items()
                     if not evidence.requires_manual_match for candidate in candidates)
    automatic = {evidence: candidates[0] for evidence, candidates in exact.items()
                 if len(candidates) == 1 and claims[candidates[0].transaction.id] == 1
                 and not evidence.requires_manual_match and evidence.id not in defer_ids}
    reserved = {candidate.transaction.id for candidate in automatic.values()}

    decisions = {}
    for evidence in pending:
        match = evidence.match
        if match:
            decisions[evidence] = MatchDecision(match.transaction, match.method,
                                                _comparison_issue(evidence, match.transaction, tolerance))
        elif candidate := automatic.get(evidence):
            transaction = candidate.transaction
            decisions[evidence] = MatchDecision(transaction, candidate.exact_method,
                                                _comparison_issue(evidence, transaction, tolerance) if compare_rewards else None)
        else:
            alternatives = tuple(candidate for candidate in ranked[evidence]
                                 if candidate.transaction.id not in reserved)[:POTENTIAL_MAX_CANDIDATES]
            if not alternatives:
                issue = ("missing_transaction", "No eligible transaction found for this evidence.")
            elif len(exact[evidence]) > 1 or any(claims[candidate.transaction.id] > 1 for candidate in exact[evidence]):
                issue = ("ambiguous_match", "More than one exact assignment fits. Confirm a transaction manually.")
            else:
                issue = ("potential_match", "Review the suggested transactions before confirming a match.")
            decisions[evidence] = MatchDecision(issue=issue, alternatives=alternatives)
    return decisions


def preview_evidence(card, rows, tolerance):
    observed = _observed_rewards(card.id)
    entries = _evidence_entries(observed, rows)
    stored_counts = Counter(entry.fingerprint for entry in observed)
    affected = {}
    seen = set()
    proposed = []
    for item in entries:
        entry, row = item.entry, item.row
        duplicate = entry.id is not None or entry in seen
        transition = item.transition and entry not in seen
        if not duplicate:
            entry.card_id = card.id
            affected[entry] = entry
        elif transition and not entry.match:
            affected[entry] = ObservedReward(
                id=entry.id, card_id=card.id, **row,
                requires_manual_match=entry.requires_manual_match,
            )
        distinct = (duplicate and entry.id is not None and not transition and not entry.withdrawn_at
                    and entry.kind not in REWARD_TRANSACTION_KINDS
                    and row["posting_status"] == entry.posting_status)
        proposed.append((dict(row, duplicate_warning=item.ambiguous, transition=transition, existing_id=entry.id,
                              allow_distinct=distinct, occurrence_count=stored_counts[entry.fingerprint]), duplicate,
                         affected.get(entry) if not duplicate or transition else None))
        seen.add(entry)
    decisions = _plan_matches([affected.get(entry, entry) for entry in observed]
                              + [entry for entry in affected if entry.id is None],
                              _transactions(card.id), tolerance)
    return [(row, duplicate, decisions.get(entry)) for row, duplicate, entry in proposed]


def reconcile_matches(card, tolerance, *, defer_ids=(), assign=True):
    transactions = _transactions(card.id)
    observed = _observed_rewards(card.id)
    if not assign:
        defer_ids = {row.id for row in observed if not row.match}
    decisions = _plan_matches(observed, transactions, tolerance, defer_ids)
    reviews = {f"match:rule:{transaction.id}": _calculation_issue(transaction) for transaction in transactions
               if transaction.calculation.confidence == "needs_review"}
    for evidence, decision in decisions.items():
        if decision.transaction and not evidence.match:
            db.session.add(_match_details(evidence, decision.transaction, decision.method))
        if decision.issue:
            reviews[f"match:evidence:{evidence.id}"] = decision.issue
            if not evidence.requires_manual_match:
                for candidate in decision.alternatives:
                    reviews[f"match:txn:{candidate.transaction.id}"] = decision.issue
            if decision.transaction and decision.issue[0] != "missing_rule":
                reviews[f"match:txn:{decision.transaction.id}"] = decision.issue
    _save_reviews(card.id, reviews, "match:")
    matched_refs = {f"coverage:txn:{d.transaction.id}" for d in decisions.values() if d.transaction}
    if matched_refs:
        ReviewItem.query.filter(ReviewItem.card_id == card.id, ReviewItem.reference.in_(matched_refs),
                                ReviewItem.resolved_at.is_(None)).update({"resolved_at": utcnow()}, synchronize_session=False)
    account_reviews = {}
    for row in observed:
        if row.withdrawn_at:
            continue
        if row.duplicate_review == "required":
            account_reviews[f"account:duplicate:{row.id}"] = (
                "ambiguous_activity", "Identical issuer rows were retained. Verify each occurrence.")
        if row.kind == "unclassified":
            account_reviews[f"account:classification:{row.id}"] = (
                "unclassified_activity", "Verify the issuer activity classification.")
    _save_reviews(card.id, account_reviews, "account:")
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


@dataclass(frozen=True)
class StatementValidation:
    start: date
    end: date
    closing_on: date | None
    expected: Decimal
    matched_expected: Decimal
    matched_observed: Decimal
    unmatched_observed: Decimal
    account_activity: dict[str, Decimal]
    issuer_earnings: Decimal | None
    matched_count: int
    unmatched_count: int
    unmatched_evidence_ids: tuple[int, ...]
    pending_evidence_ids: tuple[int, ...]
    unknown_status_ids: tuple[int, ...]
    coverage_gaps: tuple[tuple[date, date], ...]
    unassigned_posting_ids: tuple[int, ...]
    transaction_import_dates: tuple[date, date] | None
    matched_variance: Decimal
    unaccounted_earnings: Decimal | None


def validate_statement(card, *, start=None, end=None, closing_on=None):
    """Compare statement close assignments or an arbitrary inclusive posted-date range."""
    from .reward_accounts import account_for_card, coverage_gaps, movement_kind

    issuer = None
    transactions = CardTransaction.query.filter_by(card_id=card.id).options(joinedload(CardTransaction.calculation))
    if closing_on is not None:
        cycle = ReconciliationCycle.query.filter_by(card_id=card.id, closing_on=closing_on).first()
        current = transactions.filter_by(cycle_close=closing_on)
        if not cycle and current.first() is None and cycle_close(closing_on, card.closing_day) != closing_on:
            raise InputError("Choose a date that is a statement close for this card.")
        if cycle:
            issuer = next((bucket.observed for bucket in cycle.buckets if bucket.kind == "total"), None)
        previous_month = closing_on.replace(day=1) - timedelta(days=1)
        prior_closes = {row[0] for row in transactions.with_entities(CardTransaction.cycle_close).filter(
            CardTransaction.cycle_close.between(previous_month.replace(day=1), previous_month)).distinct()}
        prior_closes.update(row[0] for row in ReconciliationCycle.query.with_entities(ReconciliationCycle.closing_on)
                            .filter_by(card_id=card.id).filter(
                                ReconciliationCycle.closing_on.between(previous_month.replace(day=1), previous_month)))
        inferred = previous_month.replace(day=min(previous_month.day, closing_on.day))
        start, end = (max(prior_closes) if prior_closes else inferred) + timedelta(days=1), closing_on
        transactions = current
    else:
        if start is None or end is None or start > end:
            raise InputError("Choose a valid statement validation date range.")
        transactions = transactions.filter(CardTransaction.post_date.between(start, end))

    all_transactions = transactions.order_by(CardTransaction.id).all()
    eligible = {txn.id: txn for txn in all_transactions if txn.kind in REWARD_TRANSACTION_KINDS}
    observed = ObservedReward.query.outerjoin(RewardMatch, RewardMatch.evidence_id == ObservedReward.id).filter(
        ObservedReward.card_id == card.id, ObservedReward.withdrawn_at.is_(None),
        db.or_(RewardMatch.transaction_id.in_(eligible),
               db.and_(RewardMatch.id.is_(None), ObservedReward.activity_date.between(start, end))),
    ).options(joinedload(ObservedReward.match)).order_by(ObservedReward.id)
    matched_expected = matched_observed = unmatched_observed = ZERO
    matched_ids, unmatched_evidence, pending_ids, unknown_ids = [], [], [], []
    account_activity = defaultdict(lambda: ZERO)
    for row in observed:
        if row.posting_status == "pending":
            pending_ids.append(row.id)
            continue
        if row.posting_status == "unknown":
            unknown_ids.append(row.id)
        if row.kind not in REWARD_TRANSACTION_KINDS:
            account_activity[movement_kind(row)] += row.points
        elif row.match:
            matched_ids.append(row.match.transaction_id)
            matched_expected += eligible[row.match.transaction_id].calculation.total
            matched_observed += row.points
        else:
            unmatched_evidence.append(row.id)
            unmatched_observed += row.points
    unassigned = db.session.query(CardTransaction.id).filter(
        CardTransaction.card_id == card.id, CardTransaction.post_date.is_(None),
        CardTransaction.transaction_date.between(start, end)).order_by(CardTransaction.id)
    post_dates = [txn.post_date for txn in all_transactions if txn.post_date]
    return StatementValidation(
        start, end, closing_on, sum((txn.calculation.total for txn in eligible.values()), ZERO),
        matched_expected, matched_observed, unmatched_observed, dict(account_activity), issuer,
        len(matched_ids), len(eligible) - len(matched_ids), tuple(unmatched_evidence), tuple(pending_ids),
        tuple(unknown_ids), coverage_gaps(account_for_card(card), start, end, "posted"),
        tuple(identifier for (identifier,) in unassigned),
        (min(post_dates), max(post_dates)) if post_dates else None, matched_observed - matched_expected,
        issuer - matched_observed - unmatched_observed if issuer is not None else None,
    )
