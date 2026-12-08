"""Chase activity CSV mapping. Uploaded bytes live only for this request."""
import csv
import io
import re
from collections import Counter
from datetime import datetime
from hashlib import sha256

from ..validation import InputError, clean_text, decimal_input, fingerprint, normalize_merchant

MAX_BYTES = 512 * 1024
MAX_ROWS = 2000
MAPPING_VERSION = "chase-activity-v3"
FIELDS = {"Transaction Date", "Post Date", "Description", "Category", "Type", "Amount"}
OPTIONAL_FIELDS = {"Card", "Memo"}
FILENAME_DATE = r"(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})"
CHASE_FILENAME = re.compile(
    rf"Chase([0-9]{{4}})[ _-]*Activity(?:[ _-]*{FILENAME_DATE}(?:[ _-]+{FILENAME_DATE})*)?\.csv",
    re.IGNORECASE | re.ASCII,
)
CSV_CARD_COLUMN = "csv_card_column"
CHASE_FILENAME_VERIFIED = "chase_filename"
SELECTED_CARD_CONFIRMATION = "selected_card_confirmation"
TYPES = {
    "sale": "purchase", "payment": "payment", "return": "refund", "refund": "refund",
    "fee": "fee", "credit": "credit", "adjustment": "adjustment", "interest": "fee",
    "statement credit": "credit", "reward": "credit",
}


def _chase_date(value):
    if not re.fullmatch(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", value.strip()):
        raise ValueError
    parsed = datetime.strptime(value.strip(), "%m/%d/%Y").date()
    if not 1900 <= parsed.year <= 9998:
        raise ValueError
    return parsed.isoformat()


def parse_filename(filename, last_four):
    """Classify the original basename and extract only the four digits after Chase."""
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    match = CHASE_FILENAME.fullmatch(basename)
    if not match:
        return "noncanonical", None
    digits = match[1]
    return ("canonical_match" if digits == last_four else "canonical_mismatch"), digits


def card_verification(filename, last_four, has_card_column):
    result, digits = parse_filename(filename, last_four)
    if result == "canonical_mismatch":
        raise InputError(
            f"This file appears to belong to Chase card ending in {digits}, "
            f"but you selected the card ending in {last_four}."
        )
    if has_card_column:
        return CSV_CARD_COLUMN
    if result == "canonical_match":
        return CHASE_FILENAME_VERIFIED
    return SELECTED_CARD_CONFIRMATION


def parse_activity(raw, last_four, filename=""):
    if len(raw) > MAX_BYTES:
        raise InputError("The activity CSV must be 512 KB or smaller.")
    try:
        source = io.StringIO(raw.decode("utf-8-sig"), newline="")
        reader = csv.DictReader(source, strict=True)
        fields = reader.fieldnames or []
        if len(set(fields)) != len(fields):
            raise InputError("The CSV contains duplicate headers.")
        if not FIELDS.issubset(fields):
            raise InputError("Choose a Chase activity CSV with transaction date, post date, description, category, type and amount.")
        if set(fields) - FIELDS - OPTIONAL_FIELDS:
            raise InputError("The CSV contains unexpected headers. Only Card and Memo are optional.")
        has_card = "Card" in fields
        verification = card_verification(filename, last_four, has_card)
        rows = []
        occurrences = Counter()
        for number, row in enumerate(reader, 2):
            if len(rows) >= MAX_ROWS:
                raise InputError(f"The activity CSV can contain up to {MAX_ROWS} rows.")
            try:
                if None in row or None in row.values():
                    raise InputError("The number of columns does not match the header.")
                if has_card and row["Card"].strip() != last_four:
                    raise InputError("The Card field must match the selected card’s last four digits.")
                description = clean_text(row["Description"], "Description", 255, preserve=True, airline_ticket=True)
                merchant = normalize_merchant(description)
                if not merchant or len(merchant) > 255:
                    raise InputError("Enter a recognizable merchant description.")
                category = clean_text(row["Category"], "Category", 100, required=False, preserve=True)
                source_type = clean_text(row["Type"], "Type", 60, preserve=True)
                amount = decimal_input(row["Amount"].strip(), "amount")
                kind = TYPES.get(source_type.strip().casefold(), "other")
                if kind == "purchase" and amount >= 0:
                    raise InputError("Chase sales must have a negative amount.")
                if kind in {"payment", "refund"} and amount < 0:
                    raise InputError("Chase payments and refunds must have a positive amount.")
                transaction_date = _chase_date(row["Transaction Date"])
                post_date = _chase_date(row["Post Date"])
                if post_date < transaction_date:
                    raise InputError("Post date precedes transaction date.")
            except InputError as exc:
                raise InputError(f"CSV row {number}. {exc}") from None
            except ValueError:
                raise InputError(f"CSV row {number}. Enter transaction and post dates as MM/DD/YYYY.") from None

            key = fingerprint(transaction_date, post_date, merchant, kind, str(amount),
                              source_type.strip().casefold() if kind == "other" else None)
            occurrences[key] += 1
            rows.append(dict(
                source_row=number, fingerprint=key, occurrence=occurrences[key], kind=kind,
                source_type=source_type, description=description, merchant=merchant, issuer_category=category,
                transaction_date=transaction_date, post_date=post_date, original_amount=str(amount),
                eligible_spend=str(-amount if kind == "purchase" else amount.copy_abs() * 0),
            ))
    except (UnicodeDecodeError, csv.Error):
        raise InputError("Upload a well-formed UTF-8 Chase activity CSV.") from None

    if not rows:
        raise InputError("The activity CSV contains no transactions.")
    return sha256(raw).hexdigest(), rows, verification
