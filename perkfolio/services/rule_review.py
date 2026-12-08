"""Review card rules and apply explicitly previewed recalculations atomically."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import or_
from sqlalchemy.orm import joinedload, selectinload

from app import db
from ..models import (
    CardEarningRule, CardRuleOverride, CardTransaction, EarningProposal, ProductVersion, ProposalDecision,
    RewardCalculation, RewardMatch, utcnow,
)
from ..validation import InputError, RATE, REWARD_TRANSACTION_KINDS, clean_text, decimal_input, fingerprint, iso_date
from . import discrepancies, reconciliation
from .reward_engine import (
    CATEGORIES, _classify, _prefix, calculation_snapshot, calculate, possible_categories, product_versions_in_range,
    recalculate, rule_matches,
)

REVIEWABLE = {"open", "under_review"}
ACTIONS = {
    "review": "under_review", "reject": "rejected", "dismiss": "dismissed",
    "rounding": "dismissed", "catalog_correction": "under_review", "match_correction": "dismissed",
    "leave_unresolved": "under_review",
}


class StaleImpact(InputError):
    pass


@dataclass(frozen=True)
class Impact:
    action: str
    card_id: int
    effective_from: date
    effective_through: date
    transactions: tuple[dict, ...]
    conflicts: tuple[dict, ...]
    resolved: int
    introduced: int
    expected_before: Decimal
    expected_after: Decimal
    actual_observed: Decimal | None
    signature: str


def proposal_for_card(card, identifier):
    return EarningProposal.query.filter_by(card_id=card.id, id=identifier)


def _record(proposal, actor, action, notes=None, signature=None):
    notes = clean_text(notes, "Reviewer notes", 255, required=False, airline_ticket=True) or None
    db.session.add(ProposalDecision(proposal_id=proposal.id, actor_id=actor, action=action,
                                    terms=dict(proposal.terms), notes=notes, impact_signature=signature))
    proposal.revision += 1


def edit(proposal, changes, actor, notes=None):
    if proposal.status not in REVIEWABLE:
        raise InputError("Only open proposals and proposals under review can be edited.")
    if set(changes) - set(proposal.terms):
        raise InputError("Choose supported rule terms.")
    terms = {**proposal.terms, **changes}
    rule = _make_rule(proposal, terms, require_dates=False)
    proposal.terms = {
        "scope": rule.scope, "selector": rule.selector, "mode": rule.mode, "multiplier": str(rule.multiplier),
        "effective_from": rule.effective_from.isoformat() if rule.effective_from else None,
        "effective_through": rule.effective_through.isoformat() if rule.effective_through else None,
        "category": rule.category,
    }
    proposal.status = "under_review"
    _record(proposal, actor, "edit", notes)


def record_decision(proposal, action, actor, notes=None):
    if action not in ACTIONS or proposal.status not in REVIEWABLE:
        raise InputError("Choose a review action for an open proposal.")
    if action in {"catalog_correction", "match_correction", "rounding"} and not (notes or "").strip():
        raise InputError("Record the evidence or reason for this decision.")
    proposal.status = ACTIONS[action]
    _record(proposal, actor, action, notes)


def _make_rule(proposal, terms, *, require_dates=True):
    scope, mode = terms["scope"], terms["mode"]
    if scope not in {"merchant", "category", "promotion"} or mode not in {"total", "bonus", "classification"}:
        raise InputError("Choose a merchant, category or promotional rule and its calculation mode.")
    selector = clean_text(terms["selector"], "Rule selector", 255, airline_ticket=True)
    if scope == "category":
        if selector not in CATEGORIES or selector == "all":
            raise InputError("Choose a specific controlled category.")
    else:
        from ..validation import normalize_merchant
        selector = normalize_merchant(selector)
        if not selector:
            raise InputError("Enter a recognizable merchant selector.")
    category = terms.get("category") or None
    if ((mode == "classification" and (scope != "merchant" or category not in CATEGORIES))
            or (mode != "classification" and category is not None)):
        raise InputError("Choose a controlled category for a merchant classification correction.")
    if mode == "bonus" and scope != "promotion":
        raise InputError("Use a dated promotion for an additive bonus.")
    rate = Decimal("0") if mode == "classification" else decimal_input(str(terms["multiplier"]), "multiplier", RATE)
    if not Decimal("0") <= rate <= Decimal("50") or (mode == "bonus" and rate == 0):
        raise InputError("Choose a multiplier from 0× to 50× and use a positive additive bonus.")
    start = iso_date(terms["effective_from"], "effective start") if terms["effective_from"] else None
    end = iso_date(terms["effective_through"], "effective end") if terms["effective_through"] else None
    if require_dates and (start is None or end is None):
        raise InputError("Explicitly set both effective dates before previewing or approving a rule.")
    if start and end and start > end:
        raise InputError("The effective start must precede or equal the effective end.")
    return CardEarningRule(
        proposal_id=proposal.id, card_id=proposal.card_id, scope=scope, selector=selector, mode=mode,
        multiplier=rate, category=category, effective_from=start, effective_through=end,
    )


def _intersects(card, start, end, scope, selector, other_scope, other_selector):
    if scope == "category" and other_scope == "category":
        return selector == other_selector
    if other_scope == "category":
        scope, selector, other_scope, other_selector = other_scope, other_selector, scope, selector
    if scope == "category":
        return any(selector in possible_categories(other_selector, version, is_prefix=other_scope == "promotion")
                   for version in product_versions_in_range(card, start, end))
    if scope == "promotion" and _prefix(other_selector, selector):
        return True
    if other_scope == "promotion" and _prefix(selector, other_selector):
        return True
    return selector == other_selector


def check_manual_override(card, merchant, start, end):
    rules = CardEarningRule.query.filter(
        CardEarningRule.card_id == card.id, CardEarningRule.disabled_at.is_(None),
        CardEarningRule.effective_through >= start,
    )
    if end:
        rules = rules.filter(CardEarningRule.effective_from <= end)
    if any(_intersects(card, max(start, rule.effective_from), min(end or date.max, rule.effective_through),
                       rule.scope, rule.selector, "merchant", merchant) for rule in rules):
        raise InputError("This merchant override overlaps an approved card rule.")


def _rule_conflicts(card, rule):
    conflicts = []
    existing = CardEarningRule.query.filter(
        CardEarningRule.card_id == card.id, CardEarningRule.disabled_at.is_(None),
        CardEarningRule.effective_from <= rule.effective_through,
        CardEarningRule.effective_through >= rule.effective_from,
        CardEarningRule.proposal_id != rule.proposal_id,
    )
    for other in existing.order_by(CardEarningRule.id):
        start = max(rule.effective_from, other.effective_from)
        end = min(rule.effective_through, other.effective_through)
        if _intersects(card, start, end, rule.scope, rule.selector, other.scope, other.selector):
            conflicts.append({"kind": "approved_rule_overlap", "rule_id": other.id})
    overrides = CardRuleOverride.query.filter(
        CardRuleOverride.card_id == card.id, CardRuleOverride.effective_from <= rule.effective_through,
        or_(CardRuleOverride.effective_through.is_(None), CardRuleOverride.effective_through >= rule.effective_from),
    )
    for other in overrides.order_by(CardRuleOverride.id):
        start = max(rule.effective_from, other.effective_from)
        end = min(rule.effective_through, other.effective_through or date.max)
        if _intersects(card, start, end, rule.scope, rule.selector, "merchant", other.merchant):
            conflicts.append({"kind": "merchant_override_overlap", "rule_id": other.id})
    if rule.mode == "bonus":
        versions = ProductVersion.query.filter(
            ProductVersion.product_id == card.product_id, ProductVersion.effective_from <= rule.effective_through,
            or_(ProductVersion.effective_through.is_(None), ProductVersion.effective_through >= rule.effective_from),
        ).order_by(ProductVersion.id)
        for version in versions:
            for other in version.rules:
                start = max(rule.effective_from, version.effective_from, other.effective_from or date.min)
                end = min(rule.effective_through, version.effective_through or date.max,
                          other.effective_through or date.max)
                if other.component == "other" and start <= end and (not other.merchant_prefix or
                        _intersects(card, start, end, rule.scope, rule.selector, "promotion", other.merchant_prefix)):
                    conflicts.append({"kind": "catalog_promotion_overlap", "rule_id": other.id})
    return conflicts


def preview(card, proposal, action="apply", *, criteria=None, absolute=Decimal("0.02"), relative=Decimal("0.005")):
    if proposal.card_id != card.id:
        raise InputError("Choose a proposal for this card.")
    if action == "apply" and proposal.status in REVIEWABLE | {"approved"}:
        rule = _make_rule(proposal, proposal.terms)
    elif action in {"reverse", "recalculate"} and proposal.status == "approved":
        rule = CardEarningRule.query.filter_by(proposal_id=proposal.id, disabled_at=None).first()
        if not rule:
            raise InputError("Apply the approved rule before using this operation.")
    else:
        raise InputError("Choose an operation supported by this proposal's current status.")

    criteria = criteria or {}
    allowed = {"transaction_id", "merchant", "category", "start", "end"}
    if set(criteria) - allowed or (action != "recalculate" and criteria):
        raise InputError("Choose valid recalculation filters.")
    if "category" in criteria and criteria["category"] not in CATEGORIES:
        raise InputError("Choose a controlled calculation category.")
    start = max(rule.effective_from, iso_date(criteria["start"], "range start") if "start" in criteria else date.min)
    end = min(rule.effective_through, iso_date(criteria["end"], "range end") if "end" in criteria else date.max)
    if start > end:
        raise InputError("Choose a range within the approved effective dates.")
    query = CardTransaction.query.filter(
        CardTransaction.card_id == card.id, CardTransaction.transaction_date.between(start, end),
        CardTransaction.kind.in_(REWARD_TRANSACTION_KINDS),
    ).options(joinedload(CardTransaction.calculation).selectinload(RewardCalculation.components),
              joinedload(CardTransaction.match).joinedload(RewardMatch.evidence))
    if "transaction_id" in criteria:
        query = query.filter(CardTransaction.id == criteria["transaction_id"])
    if "merchant" in criteria:
        query = query.filter(CardTransaction.merchant == criteria["merchant"])

    conflicts = _rule_conflicts(card, rule) if action == "apply" else []
    rows = []
    resolved = introduced = 0
    for txn in query.order_by(CardTransaction.id):
        category, _ = _classify(txn, calculate(card, txn, omit_rule_id=rule.id).version)
        if ("category" in criteria and category != criteria["category"]
                or not rule_matches(rule.scope, rule.selector, txn, category)):
            continue
        before = calculation_snapshot(txn.calculation)
        after_calc = calculate(card, txn, preview_rule=rule if action == "apply" else None,
                               omit_rule_id=rule.id if action == "reverse" else None)
        after = calculation_snapshot(after_calc)
        evidence = txn.match.evidence if txn.match else None
        actual = evidence.points if evidence and not evidence.withdrawn_at and evidence.posting_status != "pending" else None
        old_variance = actual - txn.calculation.total if actual is not None else None
        new_variance = actual - after_calc.total if actual is not None else None
        if actual is not None:
            was_material = discrepancies.exceeds_tolerance(txn.calculation.total, actual, absolute, relative)
            is_material = discrepancies.exceeds_tolerance(after_calc.total, actual, absolute, relative)
            resolved += was_material and not is_material
            introduced += not was_material and is_material
        rows.append({"transaction_id": txn.id, "on": txn.transaction_date.isoformat(),
                     "amount": str(txn.original_amount), "match_id": txn.match.id if txn.match else None,
                     "evidence_id": evidence.id if evidence else None,
                     "evidence_status": evidence.posting_status if evidence else None,
                     "match_method": txn.match.method if txn.match else None, "before": before, "after": after,
                     "actual": str(actual) if actual is not None else None,
                     "old_variance": str(old_variance) if actual is not None else None,
                     "new_variance": str(new_variance) if actual is not None else None})
    if "transaction_id" in criteria and not rows:
        raise InputError("The transaction does not fall within this card's approved rule and selected filters.")
    signature = fingerprint(action, card.id, card.household_id, card.owner_id, card.product_id, proposal.id,
                            proposal.terms, criteria, rows, conflicts,
                            str(absolute), str(relative))
    actuals = [Decimal(row["actual"]) for row in rows if row["actual"] is not None]
    return Impact(action, card.id, start, end, tuple(rows), tuple(conflicts), resolved, introduced,
                  sum((Decimal(row["before"]["total"]) for row in rows), Decimal("0.00")),
                  sum((Decimal(row["after"]["total"]) for row in rows), Decimal("0.00")),
                  sum(actuals, Decimal("0.00")) if actuals else None, signature)


def approve(card, proposal, actor, signature, revision, *, absolute, relative, notes=None):
    if proposal.status not in REVIEWABLE or revision != proposal.revision:
        raise StaleImpact("The proposal changed. Review a fresh impact preview.")
    impact = preview(card, proposal, absolute=absolute, relative=relative)
    if signature != impact.signature:
        raise StaleImpact("The affected rewards changed. Review a fresh impact preview.")
    if impact.conflicts:
        raise InputError("Resolve the overlapping rules before approving.")
    if proposal.evidence.get("possible_spending_cap") and not (notes or "").strip():
        raise InputError("Record why a rule change is justified despite the possible spending cap.")
    proposal.status = "approved"
    proposal.approved_impact = signature
    _record(proposal, actor, "approve", notes, signature)


def apply(card, proposal, actor, action, signature, revision, *, criteria, absolute, relative, notes=None):
    rule = CardEarningRule.query.filter_by(proposal_id=proposal.id).first()
    if action == "apply" and rule and not rule.disabled_at and signature == proposal.approved_impact:
        return 0
    if action == "reverse" and rule and rule.disabled_at and proposal.status == "superseded":
        if proposal.approved_impact == signature:
            return 0
    if action == "recalculate" and ProposalDecision.query.filter_by(
            proposal_id=proposal.id, action=action, impact_signature=signature).first():
        return 0
    if proposal.status != "approved" or revision != proposal.revision:
        raise StaleImpact("The proposal changed. Review a fresh impact preview.")
    impact = preview(card, proposal, action, criteria=criteria, absolute=absolute, relative=relative)
    if signature != impact.signature:
        raise StaleImpact("The affected rewards changed. Review a fresh impact preview.")
    if impact.conflicts:
        raise InputError("Resolve conflicting rule assignments before applying this calculation.")
    if action == "apply":
        if proposal.approved_impact != signature:
            raise StaleImpact("The approved impact has changed. Return the proposal to review and approve the new preview.")
        db.session.add(_make_rule(proposal, proposal.terms))
    elif action == "reverse":
        rule.disabled_at, proposal.status = utcnow(), "superseded"
        proposal.approved_impact = signature
    db.session.flush()
    touched = set()
    count = 0
    for row in impact.transactions:
        txn = db.session.get(CardTransaction, row["transaction_id"])
        if recalculate(card, txn, actor, proposal_id=proposal.id, action=action):
            count += 1
            touched.add(txn.cycle_close)
    if count or action != "recalculate":
        _record(proposal, actor, action, notes, signature)
        db.session.flush()
        reconciliation.reconcile_matches(card, absolute, assign=False)
        reconciliation.refresh_cycles(card, touched)
        discrepancies.refresh_proposals(card, actor, absolute=absolute, relative=relative)
    return count


def return_to_review(proposal, actor, notes=None):
    if proposal.status != "approved" or CardEarningRule.query.filter_by(proposal_id=proposal.id).first():
        raise InputError("Only an approved rule that has not been applied can return to review.")
    proposal.status, proposal.approved_impact = "under_review", None
    _record(proposal, actor, "return_to_review", notes)
