"""Parse copied Chase Rewards Activity in its line-by-line display format."""
import re
from decimal import Decimal

from ..validation import (
    MAX_EVIDENCE_ROWS, MAX_EVIDENCE_TEXT, InputError, clean_text, normalize_merchant, validate_reward_evidence,
)

_MONTHS = {name: number for number, name in enumerate(
    "january february march april may june july august september october november december".split(), 1
)}
_MONTHS.update({name[:3]: number for name, number in _MONTHS.items()})
_MONTHS["sept"] = 9
_DATE = re.compile(r"([a-zA-Z]+)\s+([0-9]{1,2}),\s*([0-9]{4})")
_NUMBER = r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?"
_REWARD = re.compile(rf"([+-]?{_NUMBER})\s*(pts?|points?|miles?)", re.IGNORECASE)
_AMOUNT = re.compile(rf"(?:(?P<before>[+-])\$|\$(?P<after>[+-]?))\s*(?P<number>{_NUMBER})")
_AMOUNT_START = re.compile(r"[+\-−]?\$")
_MULTIPLIER = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*[x×]\s+earn", re.IGNORECASE)
_PRESENTATION = {
    "transaction details", "filter by", "all activity", "sort", "current & pending activity",
    "posted activity", "show more transaction details",
}
_TRANSFERS = {"COMBINE POINTS", "POINTS TRANSFER", "MILES TRANSFER", "MILE TRANSFER", "REWARDS TRANSFER"}
_ADJUSTMENT = re.compile(r"^(?:(?:POINTS?|MILES?|REWARDS?) ADJUSTMENT|ADJUSTMENT TO (?:POINTS?|MILES?|REWARDS?))(?: |$)")


def parse_rewards_text(text):
    if len(text) > MAX_EVIDENCE_TEXT:
        raise InputError(f"Paste up to {MAX_EVIDENCE_TEXT:,} characters of Chase rewards activity at a time.")
    lines = [line for source in text.splitlines()
             if (line := source.strip()) and " ".join(line.casefold().split()) not in _PRESENTATION]
    rows = []
    index = 0
    while index < len(lines):
        if len(rows) >= MAX_EVIDENCE_ROWS:
            raise InputError(f"Paste up to {MAX_EVIDENCE_ROWS} Chase rewards entries at a time.")
        try:
            description = lines[index]
            if (_DATE.fullmatch(description) or _AMOUNT_START.match(description)
                    or _REWARD.fullmatch(description.replace("−", "-")) or _MULTIPLIER.fullmatch(description)):
                raise InputError("Start the entry with a merchant or activity description.")
            index += 1
            activity_date = _DATE.fullmatch(lines[index]) if index < len(lines) else None
            if not activity_date or not (month := _MONTHS.get(activity_date[1].lower())):
                raise InputError("Include a Chase activity date such as Nov 23, 2026.")
            iso_day = f"{activity_date[3]}-{month:02d}-{int(activity_date[2]):02d}"
            index += 1
            earn = _MULTIPLIER.fullmatch(lines[index]) if index < len(lines) else None
            multiplier = earn[1] if earn else ""
            if earn:
                index += 1
            reward_line = lines[index].replace("−", "-") if index < len(lines) else ""
            reward = _REWARD.fullmatch(reward_line)
            if not reward:
                raise InputError("Include the reported points or miles, such as 330 pts or 16.80 miles.")
            points = reward[1].replace(",", "")
            unit = "miles" if reward[2].lower().startswith("mile") else "points"
            index += 1
            amount = ""
            if index < len(lines) and _AMOUNT_START.match(lines[index]):
                money = _AMOUNT.fullmatch(lines[index].replace("−", "-"))
                if not money:
                    raise InputError("Enter a valid dollar amount such as $1,234.56.")
                amount = (money["before"] or money["after"] or "") + money["number"].replace(",", "")
                index += 1

            description = clean_text(description, "Description", 255, airline_ticket=True)
            merchant = normalize_merchant(description)
            if merchant in _TRANSFERS:
                kind = "transfer"
            elif merchant == "ADJUSTMENT" or _ADJUSTMENT.match(merchant):
                kind = "adjustment"
            elif Decimal(points) < 0 or (amount and Decimal(amount) < 0):
                kind = "refund"
            else:
                kind = "purchase"
            row = validate_reward_evidence(
                iso_day, description, kind, amount, points, multiplier, require_amount=True, unit=unit,
            )
            rows.append(dict(row, unit=unit))
        except InputError as error:
            raise InputError(f"Chase rewards entry {len(rows) + 1}. {error}") from None
    if not rows:
        raise InputError("Paste at least one Chase rewards entry.")
    return rows
