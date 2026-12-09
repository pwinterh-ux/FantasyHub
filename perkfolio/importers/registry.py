"""Resolve the import workflow from the catalog's issuer."""
from dataclasses import dataclass
from typing import Callable

from . import chase, chase_rewards
from ..validation import InputError


@dataclass(frozen=True)
class IssuerAdapters:
    transaction_label: str
    rewards_label: str
    mapping_version: str
    max_csv_bytes: int
    parse_csv: Callable
    card_verification: Callable
    parse_rewards: Callable
    rewards_source: str


ADAPTERS = {
    "chase": IssuerAdapters(
        "Chase activity CSV", "Chase Rewards Activity text", chase.MAPPING_VERSION, chase.MAX_BYTES,
        chase.parse_activity, chase.card_verification, chase_rewards.parse_rewards_clipboard, "chase_rewards_text",
    ),
}
MAX_CSV_BYTES = max(adapter.max_csv_bytes for adapter in ADAPTERS.values())


def adapters_for(product):
    return ADAPTERS.get(product.issuer.casefold())


def validate_reward_unit(program, unit):
    if unit != program.unit:
        raise InputError(f"{program.name} accepts {program.unit}. The pasted activity reports {unit}.")
