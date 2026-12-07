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
DECIMAL_INPUT = re.compile(r"[+-]?[0-9]{1,11}(?:\.[0-9]{1,4})?")


class InputError(ValueError):
    pass


def clean_text(value, label, length, *, required=True, preserve=False):
    value = value or ""
    if (required and not value.strip()) or len(value) > length or "\x00" in value:
        raise InputError(f"{label} must contain up to {length} characters.")
    if ACCOUNT_NUMBER.search(unicodedata.normalize("NFKC", value)):
        raise InputError(f"{label} appears to contain a full card number.")
    return value if preserve else value.strip()


def normalize_merchant(value):
    value = unicodedata.normalize("NFKC", value).upper()
    return " ".join(re.findall(r"[^\W_]+", value, flags=re.UNICODE))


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


def fingerprint(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()
