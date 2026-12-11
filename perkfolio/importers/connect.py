"""Parse the extension's versioned wire format at the manual/API boundary."""
import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker

from ..validation import InputError, RATE, canonical_merchant, clean_text, decimal_input, fingerprint, iso_date, normalize_merchant

MAX_BYTES = 6 * 1024 * 1024
SCHEMA = Path(__file__).resolve().parents[2] / "browser-extension/export/session.schema.json"
FORMATS = FormatChecker()


@FORMATS.checks("date", raises=ValueError)
def valid_date(value):
    return not isinstance(value, str) or bool(iso_date(value, "capture date"))


@FORMATS.checks("uuid", raises=ValueError)
def valid_uuid(value):
    return not isinstance(value, str) or str(UUID(value)) == value.lower()


@FORMATS.checks("date-time", raises=ValueError)
def valid_timestamp(value):
    return not isinstance(value, str) or bool(
        re.fullmatch(r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)", value)
        and timestamp(value).tzinfo and 1900 <= timestamp(value).year <= 9998)


def timestamp(value):
    return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))


def utc_stamp(value):
    return timestamp(value).astimezone(timezone.utc).isoformat()


@lru_cache(maxsize=1)
def validator():
    return Draft202012Validator(json.loads(SCHEMA.read_text()), format_checker=FORMATS)


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InputError("Duplicate JSON field.")
    return result


def financial_row(row):
    amount = decimal_input(row["original_amount"], "original amount")
    shown = decimal_input(row["displayed_amount"], "displayed amount")
    kind = row["kind"]
    if shown != -amount or (kind in {"purchase", "fee"} and amount >= 0) or (
            kind in {"payment", "unknown_credit"} and amount <= 0):
        raise InputError("Displayed amount, normalized amount and inferred type disagree.")
    day = iso_date(row["transaction_date"], "transaction date")
    if row["post_date"] and iso_date(row["post_date"], "posting date") < day:
        raise InputError("Posting precedes the transaction date.")
    description = clean_text(row["description"], "Description", 255, airline_ticket=True)
    merchant = normalize_merchant(description)
    if not merchant or len(merchant) > 255:
        raise InputError("Missing or invalid merchant.")
    return dict(issuer_reference=fingerprint(row["issuer_transaction_id"]) if row.get("issuer_transaction_id") else None,
                transaction_date=day.isoformat(), post_date=row["post_date"], description=description,
                merchant=merchant, original_amount=str(amount), kind=kind,
                issuer_category=clean_text(row["issuer_category"], "Category", 100, required=False) or None)


def reward_row(row):
    detail = row["detail"] or {}
    values = {}
    for field in ("description", "transaction_date", "amount", "total_rewards", "reward_unit", "earn_rate"):
        value, enriched = row[field], detail.get(field)
        if enriched is not None and value is not None and enriched != value:
            if field == "description" and canonical_merchant(value) == canonical_merchant(enriched):
                continue
            if field not in {"amount", "total_rewards", "earn_rate"} or decimal_input(
                    value, field, RATE) != decimal_input(enriched, field, RATE):
                raise InputError("Reward list and detail fields conflict.")
        values[field] = value if value is not None else enriched
    kind = row["activity_type"]
    if detail.get("activity_type") not in {None, "unknown", kind}:
        if kind != "unknown":
            raise InputError("Reward list and detail types conflict.")
        kind = detail["activity_type"]
    if values["description"]:
        values["description"] = clean_text(values["description"], "Reward description", 255, airline_ticket=True)
    group = (row["activity_group"] or "").lower().replace("&", "and")
    status = {"current and pending activity": "pending", "posted activity": "posted"}.get(group, "unknown")
    issuer_status = (detail.get("issuer_status") or "").lower()
    if issuer_status in {"posted", "pending"}:
        if status not in {"unknown", issuer_status}:
            raise InputError("Reward posting statuses conflict.")
        status = issuer_status
    components = sorted((clean_text(c["label"], "Component", 100),
                         clean_text(c.get("description"), "Component description", 1000, required=False, airline_ticket=True),
                         str(decimal_input(c["rewards"], "Component rewards")) if c.get("rewards") is not None else "")
                        for c in detail.get("components", []))
    return dict(values, components=components, kind=kind, status=status, reference=fingerprint(detail["order_reference"])
                if detail.get("order_reference") else None)


def dataset(data, name):
    rows = data["records"]
    dates = [r["transaction_date"] for r in rows if r["transaction_date"]]
    oldest, newest = min(dates, default=None), max(dates, default=None)
    if (len(rows), oldest, newest) != (data["record_count"], data["oldest_date"], data["newest_date"]):
        raise InputError(f"{name} counts or observed dates disagree with the records.")
    loaded, available = data.get("loaded_count"), data.get("available_count")
    if (loaded is not None and loaded != len(rows)) or (available is not None and available < len(rows)):
        raise InputError("Financial loaded or available count disagrees with the records.")
    clean_text(data["parser_version"], "Parser version", 64)
    clean_text(data.get("activity_filter"), "Activity filter", 128, required=False)
    selected = data.get("selected_range")
    if selected and (selected["start"] > selected["end"] or selected["end"] > data["captured_at"][:10] or
                     dates and (oldest < selected["start"] or newest > selected["end"])):
        raise InputError("Selected range disagrees with the observed dates.")
    normalized = []
    for index, row in enumerate(rows, 1):
        try:
            fields = financial_row(row) if name == "financial" else reward_row(row)
            normalized.append(dict(fields, local_id=row["record_id"]))
        except InputError as error:
            normalized.append({"error": str(error), "row": index})
    metadata = {k: v for k, v in data.items() if k not in {"records", "page_type"}}
    return dict(metadata, dataset=name, records=normalized)


def summary(data):
    if data is None:
        return None
    data = dict(data, categories=[dict(item) for item in data["categories"]])
    clean_text(data["parser_version"], "Parser version", 64)
    clean_text(data["period_label"], "Period", 255, required=False)
    if data["total_rewards"] is not None:
        decimal_input(data["total_rewards"], "Summary total")
    for item in data["categories"]:
        clean_text(item["label"], "Summary category", 255)
        item["description"] = clean_text(item["description"], "Summary description", 1000, required=False, airline_ticket=True) or None
        if item["rewards"] is not None:
            decimal_input(item["rewards"], "Category rewards")
    return data


def parse_capture(raw):
    if len(raw) > MAX_BYTES:
        raise InputError("Upload at most 6 MiB of Connect JSON.")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_keys)
        error = next(validator().iter_errors(data), None)
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise InputError("Choose a well-formed UTF-8 Connect JSON export.") from None
    if error:
        raise InputError(f"Invalid Connect JSON at {error.json_path[:200]} ({error.validator}).")
    if not 1 <= len(data["cards"]) <= 100:
        raise InputError("Choose a capture with 1–100 cards.")
    cards = []
    for card in data["cards"]:
        financial = card.get("financial_capture")
        if data["schema_version"] == "1.0" and (financial or "proposed_matches" in card):
            raise InputError("Financial data requires schema 1.1.")
        sets = [dataset(financial, "financial")] if financial else []
        for activity in [*card.get("previous_activity_captures", []), card.get("activity_capture")]:
            if activity:
                sets.append(dataset(activity, "rewards"))
        snapshot = card.get("account_snapshot")
        if snapshot:
            clean_text(snapshot["parser_version"], "Parser version", 64)
            for key in ("available_rewards", "pending_rewards"):
                if snapshot[key] is not None:
                    decimal_input(snapshot[key], key)
        identity = card["card_identity"]
        for k in ("product_name", "household_member"):
            clean_text(identity.get(k), k, 100, required=False)
        cards.append(dict(local_id=card["card_id"], identity=identity, sets=sets, snapshot=snapshot,
                          earnings_summary=summary(card.get("earnings_summary")),
                          redemption_summary=summary(card.get("redemption_summary")),
                          proposals=card.get("proposed_matches", {}).get("matched", []),
                          unresolved=len(card.get("unresolved_enrichments", []))))
    if len({c["local_id"] for c in cards}) != len(cards):
        raise InputError("Duplicate capture card ID.")
    return dict(version=data["schema_version"], captured_at=data["captured_at"], cards=cards)
