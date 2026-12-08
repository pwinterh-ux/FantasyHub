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
MAPPING_VERSION = "chase-activity-v1"
FIELDS = {"Card", "Transaction Date", "Post Date", "Description", "Category", "Type", "Amount"}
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


def parse_activity(raw, last_four):
    if len(raw) > MAX_BYTES:
        raise InputError("The activity CSV must be 512 KB or smaller.")
    try:
        source = io.StringIO(raw.decode("utf-8-sig"), newline="")
        reader = csv.DictReader(source, strict=True)
        fields = reader.fieldnames or []
        if not FIELDS.issubset(fields) or len(set(fields)) != len(fields) or set(fields) - FIELDS - {"Memo"}:
            raise InputError("Choose a Chase activity CSV with Card, dates, description, category, type and amount.")
        rows = []
        occurrences = Counter()
        for number, row in enumerate(reader, 2):
            if len(rows) >= MAX_ROWS:
                raise InputError(f"The activity CSV can contain up to {MAX_ROWS} rows.")
            try:
                if None in row or None in row.values():
                    raise InputError("The number of columns does not match the header.")
                card = row["Card"].strip()
                if not re.fullmatch(r"[0-9]{4}", card) or card != last_four:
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
    return sha256(raw).hexdigest(), rows
