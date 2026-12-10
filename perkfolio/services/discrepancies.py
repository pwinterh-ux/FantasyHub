"""Analyze matched rewards and group transaction evidence into card-specific proposals."""
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import joinedload, selectinload

from app import db
from ..models import (
    CardTransaction, EarningProposal, ProposalDecision, RewardCalculation, RewardMatch,
)
from ..validation import RATE, fingerprint
from .reward_engine import CATEGORIES, _classify, _prefix

ZERO = Decimal("0")
CAUSE_LABELS = {
    "aligned": "Aligned", "possible_rounding_difference": "Possible issuer rounding",
    "incorrect_transaction_match": "Possible incorrect transaction match",
    "refund_reversal": "Refund reversal", "historical_rule_effective_date": "Historical earning rule dates",
    "merchant_classification_issue": "Merchant classification", "possible_spending_cap": "Possible spending cap",
    "missing_promotional_bonus": "Possible missing promotional bonus", "incorrect_category_rate": "Possible category rate",
    "incorrect_base_rate": "Possible base rate", "unexplained_discrepancy": "Unexplained reward discrepancy",
}
RULE_CAUSES = {
    "missing_promotional_bonus", "incorrect_base_rate", "incorrect_category_rate",
    "historical_rule_effective_date", "unexplained_discrepancy", "possible_spending_cap",
}


@dataclass(frozen=True)
class Discrepancy:
    transaction_id: int
    evidence_id: int
    card_id: int
    product_id: int
    transaction_date: date
    merchant: str
    merchant_group: str
    category: str
    amount: Decimal
    expected: Decimal
    actual: Decimal
    variance: Decimal
    absolute_variance: Decimal
    expected_rate: Decimal
    actual_rate: Decimal
    issuer_rate: Decimal | None
    rule_ids: tuple[int, ...]
    configured_rule_ids: tuple[int, ...]
    cause: str
    material: bool
    original_transaction_id: int | None = None


def exceeds_tolerance(expected, actual, absolute, relative):
    return abs(actual - expected) > max(absolute, abs(expected) * relative)


def matched_transactions(card, *, start=None, end=None):
    query = CardTransaction.query.filter_by(card_id=card.id).filter(CardTransaction.match.has()).options(
        joinedload(CardTransaction.calculation).selectinload(RewardCalculation.components),
        joinedload(CardTransaction.calculation).selectinload(RewardCalculation.version),
        joinedload(CardTransaction.match).joinedload(RewardMatch.evidence),
    )
    if start:
        query = query.filter(CardTransaction.transaction_date >= start)
    if end:
        query = query.filter(CardTransaction.transaction_date <= end)
    return query.order_by(CardTransaction.transaction_date, CardTransaction.id).all()


def analyze(card, transactions, *, absolute=Decimal("0.02"), relative=Decimal("0.005")):
    rows = []
    for txn in transactions:
        if (txn.card_id != card.id or txn.kind not in {"purchase", "refund"} or not txn.match
                or txn.match.evidence.withdrawn_at or txn.match.evidence.posting_status == "pending"
                or not txn.original_amount):
            continue
        calc, match = txn.calculation, txn.match
        evidence = match.evidence
        category, _ = _classify(txn, calc.version)
        if calc.classification_source == "household_override" and calc.override:
            category = calc.override.category
        elif calc.classification_source == "household_classification":
            category = next((key for key, label in CATEGORIES.items() if label == calc.category), category)
        configured = tuple(rule for rule in calc.version.rules if
                           (not rule.category or rule.category == category)
                           and (not rule.merchant_prefix or _prefix(txn.merchant, rule.merchant_prefix))) if calc.version else ()
        prefixes = [rule.merchant_prefix for rule in configured if rule.merchant_prefix]
        merchant_group = max(prefixes, key=len) if prefixes else txn.merchant
        original = None
        if txn.kind == "refund":
            candidates = [candidate for candidate in transactions
                          if candidate.kind == "purchase" and candidate.card_id == txn.card_id
                          and candidate.merchant == txn.merchant and candidate.original_amount == -txn.original_amount
                          and 0 <= (txn.transaction_date - candidate.transaction_date).days <= 180
                          and candidate.match and not candidate.match.evidence.withdrawn_at
                          and candidate.match.evidence.posting_status != "pending"]
            if len(candidates) == 1:
                original = candidates[0]
        expected = -original.match.evidence.points if original else calc.total
        basis = -txn.original_amount
        expected_rate = (expected / basis).quantize(RATE, rounding=ROUND_HALF_UP) if original else calc.multiplier
        actual_rate = (evidence.points / basis).quantize(RATE, rounding=ROUND_HALF_UP)
        material = exceeds_tolerance(expected, evidence.points, absolute, relative)
        if not material:
            cause = "possible_rounding_difference" if expected != evidence.points else "aligned"
        elif (not match.merchant_equal or match.amount_difference not in (None, ZERO)
              or all(abs(days) > 7 for days in (match.date_difference, match.post_date_difference) if days is not None)):
            cause = "incorrect_transaction_match"
        elif txn.kind == "refund":
            cause = "refund_reversal"
        elif any(rule.merchant_prefix and (rule.effective_from and txn.transaction_date < rule.effective_from
                                           or rule.effective_through and txn.transaction_date > rule.effective_through)
                 for rule in configured):
            cause = "historical_rule_effective_date"
        elif (category == "all" and txn.issuer_category and evidence.points > expected
              and calc.classification_source == "base_fallback"):
            cause = "merchant_classification_issue"
        elif expected_rate > actual_rate > 0 and any(rule.component != "base" for rule in configured):
            cause = "possible_spending_cap"
        elif expected_rate < actual_rate and (prefixes or evidence.multiplier and category != "all"):
            cause = "missing_promotional_bonus"
        elif category != "all" and configured:
            cause = "incorrect_category_rate"
        elif category == "all" and calc.version:
            cause = "incorrect_base_rate"
        else:
            cause = "unexplained_discrepancy"
        rows.append(Discrepancy(
            txn.id, evidence.id, card.id, card.product_id, txn.transaction_date, txn.merchant, merchant_group,
            category, abs(basis), expected, evidence.points, evidence.points - expected, abs(evidence.points - expected),
            expected_rate, actual_rate, evidence.multiplier,
            tuple(component.rule_id for component in calc.components if component.rule_id),
            tuple(rule.id for rule in configured), cause, material, original.id if original else None,
        ))
    return rows


def _observed_rate(row):
    if row.issuer_rate is not None and abs(row.issuer_rate * row.amount - row.actual) <= Decimal("0.02"):
        return row.issuer_rate.quantize(RATE)
    return row.actual_rate


def _money(value):
    return format(value, "f")


def evidence_record(row):
    return {key: _money(value) if isinstance(value, Decimal) else value.isoformat() if isinstance(value, date) else list(value) if isinstance(value, tuple) else value
            for key, value in asdict(row).items()}


def _group_proposals(rows):
    groups = defaultdict(list)
    for row in rows:
        observed = _observed_rate(row)
        if row.material and row.cause in RULE_CAUSES and 0 <= observed <= 50:
            groups[(row.category, row.rule_ids, row.expected_rate, observed)].append(row)
    for (category, _, expected, observed), group in groups.items():
        by_merchant = defaultdict(list)
        for row in group:
            by_merchant[row.merchant_group].append(row)
        if category != "all" and len(by_merchant) >= 2 and not any(
                row.cause == "historical_rule_effective_date" for row in group):
            yield "category", category, expected, observed, group
        else:
            for merchant, support in by_merchant.items():
                if len(support) >= 2:
                    historical = all(row.cause == "historical_rule_effective_date" for row in support)
                    prefix = any(row.merchant != merchant for row in support)
                    if historical and observed > expected:
                        yield "promotion", merchant, expected, observed, support
                    elif not prefix:
                        yield "merchant", merchant, expected, observed, support
                    else:
                        # A recognized catalog merchant prefix keeps store/ride suffixes together.
                        yield "promotion", merchant, expected, observed, support


def _proposal_data(card, rows):
    for scope, selector, expected, observed, support in _group_proposals(rows):
        earliest, latest = support[0].transaction_date, support[-1].transaction_date
        ids = {row.transaction_id for row in support}
        conflicts = [row for row in rows if row.transaction_id not in ids and (
            row.category == selector if scope == "category" else
            row.merchant_group == selector if scope == "promotion" else row.merchant == selector
        ) and earliest <= row.transaction_date <= latest and _observed_rate(row) != observed]
        key = fingerprint(scope, selector, _money(expected.quantize(RATE)), _money(observed.quantize(RATE)),
                          support[0].rule_ids)
        bonus = scope == "promotion" and observed > expected
        terms = {"scope": scope, "selector": selector, "mode": "bonus" if bonus else "total",
                 "multiplier": _money(observed - expected if bonus else observed),
                 "effective_from": None, "effective_through": None, "category": None}
        potential_cap = any(row.cause == "possible_spending_cap" for row in support)
        evidence = {
            "card_id": card.id, "product_id": card.product_id, "existing_rate": _money(expected),
            "suggested_total_rate": _money(observed), "support_count": len(support),
            "distinct_merchants": len({row.merchant_group for row in support}),
            "spend": _money(sum((row.amount for row in support), ZERO)),
            "expected": _money(sum((row.expected for row in support), ZERO)),
            "actual": _money(sum((row.actual for row in support), ZERO)),
            "variance": _money(sum((row.variance for row in support), ZERO)),
            "observed_from": earliest.isoformat(), "observed_through": latest.isoformat(),
            "evidence_strength": "limited" if conflicts or potential_cap else "moderate" if len(support) < 4 else "strong",
            "possible_spending_cap": potential_cap,
            "support": [evidence_record(row) for row in support],
            "conflicts": [evidence_record(row) for row in conflicts],
            "explanation": f"Repeated {observed.normalize():f}× observations versus {expected.normalize():f}× configured.",
            "limitations": ["Evidence is from this card.", "The observation dates do not establish promotion dates."] +
                           (["A spending cap or threshold could explain the observations."] if potential_cap else []),
        }
        yield key, terms, evidence


def refresh_proposals(card, actor_id, *, absolute, relative):
    transactions = matched_transactions(card)
    analyzed = analyze(card, transactions, absolute=absolute, relative=relative)
    from .reconciliation import _save_reviews
    reviews = {f"discrepancy:txn:{row.transaction_id}": (
        row.cause, "Issuer earnings differ from expected rewards beyond the configured tolerances.",
    ) for row in analyzed if row.material}
    _save_reviews(card.id, reviews, "discrepancy:")
    posted_purchases = {txn.id for txn in transactions if txn.kind == "purchase"}
    rows = [row for row in analyzed if row.transaction_id in posted_purchases]
    existing = {proposal.issue_key: proposal for proposal in EarningProposal.query.filter_by(card_id=card.id)}
    active = []
    for key, terms, evidence in _proposal_data(card, rows):
        proposal = existing.pop(key, None)
        if not proposal:
            proposal = EarningProposal(card_id=card.id, issue_key=key, terms=terms, evidence=evidence)
            db.session.add(proposal)
        elif proposal.status in {"open", "under_review"} and proposal.evidence != evidence:
            proposal.evidence = evidence
            proposal.revision += 1
        active.append(proposal)
    for proposal in existing.values():
        if proposal.status == "open":
            proposal.status = "superseded"
            proposal.revision += 1
            db.session.add(ProposalDecision(proposal_id=proposal.id, actor_id=actor_id, action="supersede",
                                            terms=proposal.terms))
    db.session.flush()
    return active
