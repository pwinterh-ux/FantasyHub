"""Validate imported and manually entered ledger fields."""
import hashlib
import json
import re
import unicodedata
from datetime import date
from decimal import Decimal

MONEY = Decimal("0.01")
RATE = Decimal("0.0001")
ACCOUNT_NUMBER = re.compile(r"(?<![0-9])(?:[0-9][ -]?){12,18}[0-9](?![0-9])")
# Bind each carrier alias to its ticket stock. The trailing check protects longer digit runs.
AIRLINE_TICKET = re.compile(
    r"\b(?:UNITED(?:[ \t]+AIRLINES)?[ \t]*(016)|"
    r"AMERICAN(?:[ \t]*AIR(?:LINES)?)?[ \t]*(001)|"
    r"SOUTHWEST?(?:[ \t]+AIRLINES)?[ \t]*(526))"
    r"((?:[ \t]*[0-9]){10})(?!\w|[ \t-]+[0-9])",
    re.IGNORECASE,
)
AIRLINE_CARRIERS = {"016": "UNITED", "001": "AMERICAN AIR", "526": "SOUTHWEST"}
DECIMAL_INPUT = re.compile(r"[+-]?[0-9]{1,11}(?:\.[0-9]{1,4})?")
MAX_EVIDENCE_TEXT = 32_000
MAX_EVIDENCE_ROWS = 100
EVIDENCE_KINDS = {
    "purchase": "Purchase", "refund": "Refund reversal", "transfer": "Account transfer",
    "adjustment": "Account adjustment", "partner_transfer": "Outgoing partner transfer",
    "redemption": "Redemption", "welcome_bonus": "Welcome bonus",
    "promotion_bonus": "Promotional bonus", "unclassified": "Unclassified account activity",
}
REWARD_TRANSACTION_KINDS = frozenset({"purchase", "refund"})
ACCOUNT_REWARD_KINDS = EVIDENCE_KINDS.keys() - REWARD_TRANSACTION_KINDS
POSTING_STATUSES = {"unknown", "posted", "pending"}



class InputError(ValueError):
    pass


def redact_airline_ticket(value):
    """Mask known airline ticket numbers, preserving other descriptions as entered."""
    def mask(match):
        united, american, southwest, serial = match.groups()
        carrier = AIRLINE_CARRIERS[united or american or southwest]
        last_four = "".join(serial.split())[-4:]
        return f"{carrier} TICKET XXXXXXXXX{last_four}"

    normalized = unicodedata.normalize("NFKC", value)
    redacted = AIRLINE_TICKET.sub(mask, normalized)
    return value if redacted == normalized else redacted


def clean_text(value, label, length, *, required=True, preserve=False, airline_ticket=False):
    value = value or ""
    if (required and not value.strip()) or len(value) > length or "\x00" in value:
        raise InputError(f"{label} must contain up to {length} characters.")
    if airline_ticket:
        value = redact_airline_ticket(value)
        if len(value) > length:
            raise InputError(f"{label} must contain up to {length} characters.")
    normalized = unicodedata.normalize("NFKC", value)
    if ACCOUNT_NUMBER.search(normalized):
        raise InputError(f"{label} appears to contain a full card number.")
    return value if preserve else value.strip()


def normalize_merchant(value):
    value = unicodedata.normalize("NFKC", value).upper()
    return " ".join(re.findall(r"[^\W_]+", value, flags=re.UNICODE))


def canonical_merchant(description):
    return normalize_merchant(redact_airline_ticket(description))


def decimal_input(value, label, quantum=MONEY):
    if not DECIMAL_INPUT.fullmatch(value or ""):
        raise InputError(f"Enter a valid decimal for {label}.")
    parsed = Decimal(value)
    rounded = parsed.quantize(quantum)
    if parsed != rounded:
        raise InputError(f"{label} has too many decimal places.")
    return abs(rounded) if rounded.is_zero() else rounded


def iso_date(value, label):
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value or ""):
            raise ValueError
        parsed = date.fromisoformat(value)
        if not 1900 <= parsed.year <= 9998:
            raise ValueError
        return parsed
    except ValueError:
        raise InputError(f"Enter a valid date for {label}.") from None


def validate_reward_evidence(activity_date, description, kind, amount, points, multiplier, *,
                             require_amount=False, unit="points", posting_status="unknown"):
    activity_date = iso_date(activity_date, "activity date")
    description = clean_text(description, "Description", 255, airline_ticket=True)
    merchant = normalize_merchant(description)
    if not merchant or len(merchant) > 255:
        raise InputError("Enter a recognizable description.")
    if merchant == "COMBINE POINTS":
        kind = "transfer"
    if kind not in EVIDENCE_KINDS:
        raise InputError("Choose a supported purchase, refund or account activity type.")
    amount = abs(decimal_input(amount, "purchase amount")) if amount else None
    points = decimal_input(points, f"observed {unit}")
    multiplier = decimal_input(multiplier, "reported multiplier", RATE) if multiplier else None
    if kind in REWARD_TRANSACTION_KINDS:
        if require_amount and amount is None:
            raise InputError("Include a dollar amount for a purchase or refund.")
        if (kind == "purchase" and points < 0) or (kind == "refund" and points > 0):
            raise InputError(f"Purchase {unit} must be positive and refund {unit} negative, or zero.")
    elif amount is not None or multiplier is not None:
        raise InputError("Leave amount and multiplier empty for account activity.")
    if kind in {"partner_transfer", "redemption"} and points > 0:
        raise InputError(f"Redemption {unit} must be negative or zero.")
    if posting_status not in POSTING_STATUSES:
        raise InputError("Choose posted, pending or unknown activity status.")
    if multiplier is not None and not 0 <= multiplier <= 100:
        raise InputError("The reported multiplier must be between 0 and 100.")
    return dict(activity_date=activity_date, description=description, merchant=merchant, kind=kind,
                amount=amount, points=points, multiplier=multiplier, posting_status=posting_status)


def fingerprint(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()
