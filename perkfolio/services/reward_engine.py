"""Apply product versions and persist a component snapshot at import."""
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import or_

from app import db
from ..models import (
    CardEarningRule, CardRuleOverride, ProductVersion, RewardCalculation, RewardCalculationAudit, RewardComponent, utcnow,
)
from ..validation import MONEY

CATEGORIES = {
    "all": "All purchases", "dining": "Dining", "groceries": "Groceries", "online_groceries": "Online groceries",
    "gas_ev": "Gas and EV charging", "travel": "Travel", "airlines": "Airlines", "hotels": "Hotels",
    "rental_cars": "Rental cars", "transit": "Transit", "rideshare": "Rideshare", "streaming": "Streaming",
    "phone_internet_cable": "Phone, internet and cable", "shipping": "Shipping",
    "office_supplies": "Office supplies", "drugstores": "Drugstores", "rotating": "Rotating category",
    "issuer_portal": "Issuer portal", "general_merchandise": "General merchandise", "custom": "Custom category",
    "vacation_homes": "Vacation homes", "united": "United purchases", "peloton": "Peloton",
}
COMMON_RATES = ("0", "1", "1.5", "2", "3", "4", "5", "6", "10")
ISSUER_CATEGORIES = {
    "travel": "travel",
    "dining": "dining", "food & drink": "dining", "restaurants": "dining", "dining/restaurants": "dining",
    "hotels": "hotels", "hotel": "hotels",
    "gas": "gas_ev", "gas stations and ev charging": "gas_ev", "gas stations & ev charging": "gas_ev",
    "gas and ev charging": "gas_ev", "gas/ev charging": "gas_ev",
    "streaming": "streaming", "top streaming services": "streaming",
    "groceries": "groceries", "online groceries": "online_groceries",
    "phone, internet and cable": "phone_internet_cable", "phone, internet, and cable": "phone_internet_cable",
    "phone/internet/cable": "phone_internet_cable",
    "shipping": "shipping", "chase travel": "issuer_portal", "issuer portal": "issuer_portal",
    "vacation homes": "vacation_homes",
    "general merchandise": "general_merchandise", "merchandise & inventory": "general_merchandise",
}
MERCHANT_CATEGORIES = {
    "COMCAST": "phone_internet_cable", "XFINITY": "phone_internet_cable",
    "LYFT": "travel", "UNITED": "united", "PELOTON": "peloton",
}
ZERO = Decimal("0")


def _effective(model, on_date):
    return (
        or_(model.effective_from.is_(None), model.effective_from <= on_date),
        or_(model.effective_through.is_(None), model.effective_through >= on_date),
    )


def _prefix(merchant, prefix):
    return merchant == prefix or merchant.startswith(prefix + " ")


def _classify(transaction, version):
    # Preserve broad travel classification for products without a dedicated merchant rule.
    categories = {rule.category for rule in version.rules} if version else set()
    for prefix, category in MERCHANT_CATEGORIES.items():
        if _prefix(transaction.merchant, prefix) and (category not in {"united", "peloton"} or category in categories):
            return category, "merchant_mapping"
    category = ISSUER_CATEGORIES.get((transaction.issuer_category or "").casefold().strip())
    if category in {"hotels", "vacation_homes", "issuer_portal"} and category not in categories and "travel" in categories:
        category = "travel"
    return (category, "issuer_category") if category else ("all", "base_fallback")


def rule_matches(scope, selector, transaction, category):
    if scope == "category":
        return category == selector
    if scope == "promotion":
        return _prefix(transaction.merchant, selector)
    return transaction.merchant == selector


def applicable_card_rules(card, transaction, category):
    return [rule for rule in CardEarningRule.query.filter_by(card_id=card.id, disabled_at=None).filter(
        *_effective(CardEarningRule, transaction.transaction_date)).order_by(CardEarningRule.id)
            if rule_matches(rule.scope, rule.selector, transaction, category)]


def calculate(card, transaction, *, preview_rule=None, omit_rule_id=None):
    on_date = transaction.transaction_date
    version = ProductVersion.query.filter_by(product_id=card.product_id).filter(
        *_effective(ProductVersion, on_date)).order_by(ProductVersion.effective_from.desc()).first()
    if any(start and on_date < start for start in (card.product_started_on, card.reward_enrolled_on)):
        version = None
    category, source = _classify(transaction, version)
    eligible = transaction.kind in {"purchase", "refund"}
    override = None
    if eligible:
        override = CardRuleOverride.query.filter_by(card_id=card.id, merchant=transaction.merchant).filter(
            *_effective(CardRuleOverride, on_date)).order_by(CardRuleOverride.effective_from.desc()).first()
        if override:
            category, source = override.category, "household_override"

    result = RewardCalculation(
        version=version, program_id=card.product.program_id, override_id=override.id if override else None,
        category=override.custom_category if override and override.category == "custom" else CATEGORIES[category],
        classification_source=source if eligible else "ineligible",
        confidence=("needs_review" if not version else "estimated" if transaction.kind == "refund"
                    or source in {"issuer_category", "base_fallback"} else "calculated") if eligible else "excluded",
        total=ZERO, multiplier=ZERO,
    )
    if not eligible or not version:
        return result
    selected = [rule for rule in applicable_card_rules(card, transaction, category) if rule.id != omit_rule_id]
    if preview_rule and rule_matches(preview_rule.scope, preview_rule.selector, transaction, category):
        selected.append(preview_rule)
    approved = selected[0] if len(selected) == 1 and not override else None
    if approved and approved.category:
        category = approved.category
        result.category, result.classification_source = CATEGORIES[category], "household_classification"
    basis = -transaction.original_amount
    for rule in version.rules:
        if ((rule.category and rule.category != category)
                or (rule.merchant_prefix and not _prefix(transaction.merchant, rule.merchant_prefix))
                or (override and rule.component != "base")):
            continue
        if rule.effective_from and on_date < rule.effective_from:
            if rule.merchant_prefix and rule.effective_through is None:
                result.confidence = "needs_review"
            continue
        if rule.effective_through and on_date > rule.effective_through:
            continue
        _add_component(result, basis, rule.component, rule.label, rule.multiplier, rule.id)
    if approved and approved.mode == "total":
        result.components = [component for component in result.components if component.bucket == "base"]
        result.total = sum((component.points for component in result.components), ZERO)
        result.multiplier = sum((component.multiplier for component in result.components), ZERO)
        bucket = "category" if approved.scope == "category" else "other"
        _add_component(result, basis, bucket, f"Approved card rate (proposal {approved.proposal_id})",
                       approved.multiplier - result.multiplier)
        result.confidence = "calculated"
    elif approved and approved.mode == "bonus":
        # An issuer promotion for the same purchase takes precedence over a household bonus.
        if not any(component.bucket == "other" for component in result.components):
            _add_component(result, basis, "other", f"Approved card promotion (proposal {approved.proposal_id})",
                           approved.multiplier)
            result.confidence = "calculated"
    if override:
        _add_component(result, basis, "other", "Household rate override", override.total_multiplier - result.multiplier)
    if not any(component.bucket == "base" for component in result.components) and not override:
        result.confidence = "needs_review"
    return result


def calculation_snapshot(calculation):
    return {
        "total": format(calculation.total, ".2f"), "multiplier": format(calculation.multiplier, ".4f"),
        "program_id": calculation.program_id, "version_id": calculation.version.id if calculation.version else None,
        "override_id": calculation.override_id,
        "category": calculation.category, "classification_source": calculation.classification_source,
        "confidence": calculation.confidence,
        "components": [{"rule_id": row.rule_id, "bucket": row.bucket, "label": row.label,
                        "multiplier": format(row.multiplier, ".4f"), "points": format(row.points, ".2f")}
                       for row in calculation.components],
    }


def recalculate(card, transaction, actor_id, *, proposal_id=None, action="recalculate"):
    updated = calculate(card, transaction)
    prior = calculation_snapshot(transaction.calculation)
    proposed = calculation_snapshot(updated)
    if prior == proposed:
        return False
    current = transaction.calculation
    for name in ("program_id", "version", "override_id", "category", "classification_source",
                 "confidence", "total", "multiplier"):
        setattr(current, name, getattr(updated, name))
    current.components = updated.components[:]
    current.recalculated_by = actor_id
    current.calculated_at = utcnow()
    db.session.add(RewardCalculationAudit(transaction_id=transaction.id, proposal_id=proposal_id,
                                         actor_id=actor_id, action=action, before=prior, after=proposed))
    return True


def _add_component(result, basis, bucket, label, multiplier, rule_id=None):
    points = (basis * multiplier).quantize(MONEY, rounding=ROUND_HALF_UP)
    result.components.append(RewardComponent(
        rule_id=rule_id, bucket=bucket, label=label, multiplier=multiplier, points=points,
    ))
    result.multiplier += multiplier
    result.total += points
