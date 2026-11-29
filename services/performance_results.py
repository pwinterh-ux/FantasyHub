"""Provider-independent inputs to historical performance storage."""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

LAST_WEEK = 18
READY, BYE, PARTIAL, UNAVAILABLE, UNSUPPORTED, PENDING = (
    "ready", "bye", "partial", "unavailable", "unsupported", "pending"
)
COMPLETE = {READY, BYE}
OPPOSITE = {"W": "L", "L": "W", "T": "T"}


class ProviderError(ValueError):
    """A safe diagnostic suitable for display without provider response content."""


@dataclass(frozen=True)
class Result:
    key: str
    kind: str
    result: str
    opponent: str | None = None


@dataclass
class Week:
    status: str = UNAVAILABLE
    note: str | None = None
    scores: dict[str, Decimal] = field(default_factory=dict)
    results: list[Result] = field(default_factory=list)
    scores_complete: bool = False
    league_size: int = 0


def score(value):
    try:
        points = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return points if points.is_finite() and points.copy_abs() < Decimal("1e14") else None


def compare(left, right):
    return "W" if left > right else "L" if left < right else "T"


def positive_int(value):
    if isinstance(value, bool):
        return None
    digits = str(value)
    if len(digits) <= 40 and digits.isascii() and digits.isdigit():
        return int(digits) or None
    return None
