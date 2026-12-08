"""Effective-dated Perkfolio catalog. Rates are additive within a product version."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app import db
from .models import CardProduct, EarningRule, ProductVersion, RewardProgram

PROGRAMS = {
    "chase-ur": ("Chase Ultimate Rewards", "points"),
    "united-mileageplus": ("United MileagePlus", "miles"),
}
JANUARY_2026 = date(2026, 1, 1)
SAPPHIRE_SCREENSHOT_DATE = date(2026, 12, 8)
INK_PREFERRED = "chase-ink-business-preferred"


@dataclass(frozen=True)
class Rule:
    code: str
    label: str
    component: str
    multiplier: Decimal
    category: str | None = None
    merchant_prefix: str | None = None
    start: date | None = None
    end: date | None = None
    source: str | None = None


@dataclass(frozen=True)
class Product:
    code: str
    name: str
    version: str
    start: date
    source: str
    rules: tuple[Rule, ...]
    program: str = "chase-ur"


PRODUCTS = (
    Product(INK_PREFERRED, "Ink Business Preferred", "Ink Preferred v1", date(2016, 11, 1),
            "Phase 1 catalog terms", (
                Rule("base", "Eligible purchases", "base", Decimal("1")),
                Rule("telecom", "Phone, internet and cable", "category", Decimal("2"), "phone_internet_cable"),
                Rule("travel", "Travel", "category", Decimal("2"), "travel"),
                Rule("shipping", "Shipping", "category", Decimal("2"), "shipping"),
                Rule("lyft-promotion", "Lyft promotion", "other", Decimal("2"), "travel", "LYFT",
                     date(2026, 11, 16), date(2026, 11, 21), "Phase 1 issuer validation"),
            )),
    Product("chase-ink-business-unlimited", "Ink Business Unlimited", "Ink Unlimited 2026", JANUARY_2026,
            "User-supplied Chase Rewards Activity screenshot, 2026-12-08.", (
                Rule("base", "Eligible purchases", "base", Decimal("1.5")),
                Rule("lyft-promotion", "Lyft promotion", "other", Decimal("3.5"), "travel", "LYFT"),
            )),
    Product("chase-sapphire-preferred", "Sapphire Preferred", "Sapphire Preferred 2026", JANUARY_2026,
            "User-supplied Chase Sapphire Rewards screenshot, 2026-12-08.", (
                Rule("base", "Eligible purchases", "base", Decimal("1")),
                Rule("chase-travel", "Chase Travel", "category", Decimal("4"), "issuer_portal"),
                Rule("dining", "Dining", "category", Decimal("2"), "dining"),
                Rule("streaming", "Top streaming services", "category", Decimal("2"), "streaming"),
                Rule("gas-ev", "Gas stations and EV charging", "category", Decimal("2"), "gas_ev"),
                Rule("online-groceries", "Online groceries", "category", Decimal("2"), "online_groceries"),
                Rule("vacation-homes", "Vacation homes", "category", Decimal("2"), "vacation_homes"),
                Rule("travel", "General travel", "category", Decimal("1"), "travel"),
                Rule("lyft-promotion", "Lyft promotion", "other", Decimal("3"), "travel", "LYFT", SAPPHIRE_SCREENSHOT_DATE),
                Rule("peloton-promotion", "Peloton promotion", "other", Decimal("4"), "peloton", "PELOTON",
                     SAPPHIRE_SCREENSHOT_DATE),
            )),
    Product("chase-freedom-unlimited", "Freedom Unlimited", "Freedom Unlimited 2026", JANUARY_2026,
            "User-confirmed Freedom Unlimited account earning display, 2026-12-08.", (
                Rule("base", "Eligible purchases", "base", Decimal("1.5")),
                Rule("lyft-promotion", "Lyft promotion", "other", Decimal("0.5"), "travel", "LYFT"),
            )),
    Product("chase-united-explorer", "United Explorer", "United Explorer April 2026", date(2026, 4, 2),
            "User-supplied United Explorer Rewards screenshot; United rate effective 2026-04-02.", (
                Rule("base", "Eligible purchases", "base", Decimal("1")),
                Rule("united", "United purchases", "category", Decimal("2"), "united", "UNITED"),
                Rule("hotels", "Hotels", "category", Decimal("1"), "hotels"),
                Rule("dining", "Restaurants", "category", Decimal("1"), "dining"),
            ), program="united-mileageplus"),
)


def _upsert(row, model, identity, values):
    if row is None:
        row = model(**identity)
        db.session.add(row)
    for field, value in values.items():
        setattr(row, field, value)
    return row


def sync_catalog():
    """Synchronize catalog rows in place. The caller owns the transaction."""
    programs = {row.code: row for row in RewardProgram.query.all()}
    products = {row.code: row for row in CardProduct.query.all()}
    versions = {(row.product_id, row.effective_from): row for row in ProductVersion.query.all()}
    rules = {(row.version_id, row.code): row for row in EarningRule.query.all()}

    for code, (name, unit) in PROGRAMS.items():
        programs[code] = _upsert(programs.get(code), RewardProgram, {"code": code}, {"name": name, "unit": unit})
    for definition in PRODUCTS:
        product = _upsert(products.get(definition.code), CardProduct, {"code": definition.code}, {
            "issuer": "Chase", "name": f"Chase {definition.name}", "program": programs[definition.program],
        })
        db.session.flush()
        version = _upsert(versions.get((product.id, definition.start)), ProductVersion,
                          {"product_id": product.id, "effective_from": definition.start},
                          {"label": definition.version})
        db.session.flush()
        for rule in definition.rules:
            existing = rules.get((version.id, rule.code))
            if existing is not None and definition.code == INK_PREFERRED:
                continue
            # Existing Ink Preferred rules without individual dates inherit the original version window.
            start = rule.start or (definition.start if definition.code != INK_PREFERRED else None)
            source = rule.source or definition.source
            if rule.component == "other" and rule.end is None:
                source += " Promotion end unverified."
            _upsert(existing, EarningRule, {"version_id": version.id, "code": rule.code}, {
                "label": rule.label, "component": rule.component, "category": rule.category,
                "merchant_prefix": rule.merchant_prefix, "multiplier": rule.multiplier,
                "effective_from": start, "source": source,
                **({"effective_through": rule.end} if existing is None or rule.end is not None else {}),
            })
