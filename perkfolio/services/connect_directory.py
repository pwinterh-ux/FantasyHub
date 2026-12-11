"""Build the extension's household directory from confirmed Connect receipts."""
from datetime import date

from app import db
from ..models import HouseholdCard, ImportBatch
from . import connect_import, household_reset


def checkpoints(receipt, card):
    result = {}
    for name in ("financial", "rewards"):
        if name not in card.get("datasets", []) or any(
            row.get("dataset") == name for row in card.get("review", [])
        ):
            continue
        observations = [o for o in card.get("observations", []) if o["dataset"] == name]
        through = max((o.get("newest_date") or (o.get("verified") or [None, ""])[1]
                       for o in observations), default="")
        if through:
            result[name] = dict(through=through, imported_at=receipt["imported_at"],
                                coverage=card["coverage"][name])
    return result


def directory(household, actor):
    generation = household_reset.generation(household.id)
    cards = {}
    for c in connect_import.household_cards(household.id, actor):
        program = c.product.program
        cards[c.id] = dict(id=c.id, active=c.opened_on <= date.today(), checkpoints={},
                           identity=dict(perkfolio_card_id=c.id, product_name=c.product.name,
                                         issuer=c.product.issuer.lower(), last_four=c.last_four,
                                         household_member=c.owner.name, reward_unit=program.unit,
                                         reward_program={"united-mileageplus": "united_mileageplus",
                                                         "chase-ur": "ultimate_rewards"}.get(program.code, program.code)))
    query = db.session.query(ImportBatch.preview["receipt"]).join(
        HouseholdCard, HouseholdCard.id == ImportBatch.card_id).filter(
        HouseholdCard.household_id == household.id, ImportBatch.state == "confirmed",
        ImportBatch.mapping_version == connect_import.VERSION).order_by(ImportBatch.confirmed_at, ImportBatch.id)
    for (receipt,) in query.yield_per(50):
        if not receipt or receipt.get("activity_generation", 0) != generation:
            continue
        for card in receipt["cards"]:
            if card["card_id"] in cards:
                latest = cards[card["card_id"]]["checkpoints"]
                for name, checkpoint in checkpoints(receipt, card).items():
                    if name in latest:
                        checkpoint["through"] = max(checkpoint["through"], latest[name]["through"])
                    latest[name] = checkpoint
                for name in latest:
                    if name in card.get("coverage", {}):
                        latest[name]["coverage"] = card["coverage"][name]
    return dict(id=household.id, name=household.name, generation=generation, cards=list(cards.values()))
