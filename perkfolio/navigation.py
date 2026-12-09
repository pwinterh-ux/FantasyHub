"""Perkfolio destinations and the routes that belong to each section."""
from dataclasses import dataclass

from flask import url_for


@dataclass(frozen=True)
class Destination:
    label: str
    endpoint: str
    routes: tuple[str, ...] = ()
    area: str = "primary"
    household_arg: str = "household"


DESTINATIONS = (
    Destination("Overview", "perkfolio.overview", ("perkfolio.index",)),
    Destination("Cards", "perkfolio.cards", ("perkfolio.add_card", "perkfolio.edit_card", "perkfolio.card_rules")),
    Destination("Activity", "perkfolio.activity_page"),
    Destination("Rewards", "perkfolio.rewards", ("perkfolio.record_reward_balance",)),
    Destination("Imports & review", "perkfolio.imports_review", (
        "perkfolio.import_activity", "perkfolio.preview", "perkfolio.reconcile", "perkfolio.preview_rewards",
        "perkfolio.match",
    ), area="utility"),
    Destination("Household settings", "perkfolio.settings", area="account", household_arg="household_id"),
)


def navigation(household_id, endpoint):
    groups = {"primary": [], "utility": [], "account": []}
    for destination in DESTINATIONS:
        if destination.area == "account" and household_id is None:
            continue
        kwargs = {destination.household_arg: household_id} if household_id is not None else {}
        groups[destination.area].append({
            "label": destination.label,
            "url": url_for(destination.endpoint, **kwargs),
            "active": endpoint in (destination.endpoint, *destination.routes),
        })
    return groups
