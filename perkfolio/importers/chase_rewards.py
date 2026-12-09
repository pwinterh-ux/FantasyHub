"""Parse and consolidate observations copied from Chase Rewards Activity."""
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import groupby, pairwise

from ..validation import (
    AIRLINE_TICKET, MAX_EVIDENCE_ROWS, MAX_EVIDENCE_TEXT, InputError, canonical_merchant,
    clean_text, iso_date, redact_airline_ticket, validate_reward_evidence,
)

_MONTHS = {name: number for number, name in enumerate(
    "january february march april may june july august september october november december".split(), 1
)}
_MONTHS.update({name[:3]: number for name, number in _MONTHS.items()})
_MONTHS["sept"] = 9
# The four-digit year can run directly into the earning multiplier, including a decimal rate.
_DATE = re.compile(r"\b([a-z]+) ([0-9]{1,2}), *([0-9]{4})(?=\D|$|[0-9.]+ *[x×] *earn(?![a-z]))", re.I)
_DATE_LIKE = re.compile(rf"\b(?:{'|'.join(_MONTHS)}) [0-9]+(?:, *| +)[0-9]{{2,}}", re.I)
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_UNIT = r"(?:points?|pts?|miles?)(?![a-z])"
_REWARD = re.compile(rf"([+\-−]?{_NUMBER}) *({_UNIT})", re.I)
_MULTIPLIER = re.compile(r"([0-9]+(?:\.[0-9]+)?) *[x×] *earn(?![a-z])", re.I)
_AMOUNT = re.compile(
    rf"(?:(?P<before>[+\-−])\$|\$(?P<after>[+\-−]?)) *(?P<number>{_NUMBER})"
    rf"(?=$|[^0-9.,]|,(?![0-9])|,(?=[+\-−]?{_NUMBER} *(?:{_UNIT}|[x×] *earn)))",
    re.I,
)
_AMOUNT_START = re.compile(r"[+\-−]?\$")
_MULTIPLIER_LIKE = re.compile(r"[+\-−\d.]* *[x×] *earn\b", re.I)
_REWARD_LIKE = re.compile(rf"[+\-−\d.,]+ *{_UNIT}", re.I)
_SEPARATORS = " ,;|•·"
_PRESENTATION = {
    "transaction details", "filter by", "all activity", "sort", "show more transaction details",
}
_TRANSFERS = {"COMBINE POINTS", "POINTS TRANSFER", "MILES TRANSFER", "MILE TRANSFER", "REWARDS TRANSFER"}
_ADJUSTMENT = re.compile(r"^(?:(?:POINTS?|MILES?|REWARDS?) ADJUSTMENT|ADJUSTMENT TO (?:POINTS?|MILES?|REWARDS?))(?: |$)")
_SECTIONS = {"current & pending activity": "pending", "posted activity": "posted"}
_LABELS = {
    "purchase": "purchase", "earn": "purchase", "earnings": "purchase", "refund": "refund",
    "return": "refund", "redemption": "redemption", "transfer": "transfer", "adjustment": "adjustment",
    "welcome bonus": "welcome_bonus", "sign-up bonus": "welcome_bonus", "promotional bonus": "promotion_bonus",
    "promotion": "promotion_bonus", "bonus": "unclassified", "other activity": "unclassified",
}
_LABEL = re.compile(r"(?:%s)(?![a-z])" % "|".join(sorted(_LABELS, key=len, reverse=True)), re.I)
_FIELDS = {
    "activity_date": "activity date", "kind": "activity type", "amount": "dollar amount",
    "points": "rewards amount", "unit": "rewards currency", "multiplier": "earning multiplier",
}


@dataclass(frozen=True)
class RewardsClipboard:
    rows: list[dict]
    locations: list[str]
    representations: int


@dataclass
class _Entry:
    number: int
    start: int
    end: int
    description: str
    posting_status: str
    section: int
    inline: bool = False
    fields: dict = field(default_factory=dict)

    def location(self, description=None):
        description = redact_airline_ticket(self.description if description is None else description)
        description = re.sub(r"\d(?:[ ./-]?\d){4,}", "[masked]", unicodedata.normalize("NFKC", description))
        description = "".join(c for c in description if c.isprintable())
        lines = f"line {self.start}" if self.start == self.end else f"lines {self.start}–{self.end}"
        return f"Chase rewards entry {self.number}. {lines}" + (f" ({description[:80]})" if description else "")

    def error(self, message):
        return InputError(f"{self.location()}. {message}")

    def add_fields(self, **values):
        for key, value in values.items():
            if key in self.fields:
                raise self.error(f"Conflicting or repeated {_FIELDS[key]} in the same entry.")
            self.fields[key] = value


@dataclass(frozen=True)
class _Representation:
    entry: _Entry
    row: dict
    tickets: tuple[str, ...]


def _classify(merchant, kind, amount, points):
    if merchant in {"TRANSFER POINTS TO PARTNERS", "TRANSFER MILES TO PARTNERS"}:
        return "partner_transfer"
    if merchant in _TRANSFERS:
        return "transfer"
    if merchant == "ADJUSTMENT" or _ADJUSTMENT.match(merchant):
        return "adjustment"
    if re.match(r"^(?:WELCOME|SIGN UP|NEW CARDMEMBER) (?:POINTS |MILES )?BONUS(?: |$)", merchant):
        return "welcome_bonus"
    if re.match(r"^(?:PROMOTIONAL|PROMOTION) (?:POINTS |MILES )?BONUS(?: |$)", merchant):
        return "promotion_bonus"
    if kind:
        return kind
    if merchant in {"REDEMPTION", "REWARDS REDEMPTION", "POINTS REDEMPTION", "MILES REDEMPTION", "PARTNER REDEMPTION"}:
        return "redemption"
    return "refund" if Decimal(points) < 0 or (amount and Decimal(amount) < 0) else "purchase"


def _numeric(value):
    return value.replace(",", "").replace("−", "-")


def _read_field(text, *, allow_label):
    if activity_date := _DATE.match(text):
        month, day, year = activity_date.groups()
        if month.casefold() not in _MONTHS:
            raise InputError("Enter a valid date for the Chase activity date.")
        return activity_date.end(), {"activity_date": f"{year}-{_MONTHS[month.casefold()]:02d}-{int(day):02d}"}
    if _DATE_LIKE.match(text):
        raise InputError("Enter a valid Chase activity date such as Nov 23, 2026.")
    if earn := _MULTIPLIER.match(text):
        return earn.end(), {"multiplier": earn[1]}
    if _MULTIPLIER_LIKE.match(text):
        raise InputError("Enter a valid earning multiplier such as 1.5x earn.")
    if reward := _REWARD.match(text):
        unit = "miles" if reward[2].casefold().startswith("mile") else "points"
        return reward.end(), {"points": _numeric(reward[1]), "unit": unit}
    if _REWARD_LIKE.match(text):
        raise InputError("Enter valid reported points or miles such as 330 pts or 16.80 miles.")
    if amount := _AMOUNT.match(text):
        return amount.end(), {"amount": _numeric((amount["before"] or amount["after"] or "") + amount["number"])}
    if _AMOUNT_START.match(text):
        raise InputError("Enter a valid dollar amount such as $1,234.56.")
    if allow_label and (label := _LABEL.match(text)):
        tail = text[label.end():].lstrip(_SEPARATORS)
        # A label can also be an activity description. Consume it as a label
        # only when it stands alone or introduces further fields.
        if not tail or _REWARD.match(tail) or _MULTIPLIER.match(tail) or _AMOUNT_START.match(tail):
            return label.end(), {"kind": _LABELS[label[0].casefold()]}
    return None


def _validate_entry(entry):
    try:
        description = clean_text(entry.description, "Description", 255, airline_ticket=True)
        values = entry.fields
        if "activity_date" not in values:
            raise InputError("Missing Chase activity date. Include a date such as Nov 23, 2026.")
        iso_date(values["activity_date"], "activity date")
        if "points" not in values:
            raise InputError("Missing rewards amount. Include the reported points or miles.")
        merchant = canonical_merchant(description)
        amount = values.get("amount", "")
        kind = _classify(merchant, values.get("kind"), amount, values["points"])
        if kind in {"purchase", "refund"} and not amount:
            raise InputError("Include a dollar amount for a purchase or refund. If this is account activity, "
                             "include a recognized activity description or type.")
        row = validate_reward_evidence(
            values["activity_date"], description, kind, amount, values["points"], values.get("multiplier", ""),
            require_amount=True, unit=values["unit"], posting_status=entry.posting_status,
        )
    except InputError as error:
        raise entry.error(str(error)) from None
    # Full ticket references only participate in clipboard pairing and never leave the parser.
    tickets = tuple(
        (united or american or southwest) + "".join(serial.split())
        for united, american, southwest, serial in AIRLINE_TICKET.findall(unicodedata.normalize("NFKC", entry.description))
    )
    return _Representation(entry, dict(row, unit=values["unit"]), tickets)


def _representations(text):
    lines = [(number, line) for number, source in enumerate(text.splitlines(), 1)
             if (line := " ".join(source.split())) and line.casefold() not in _PRESENTATION]
    entry = None
    number, section, status = 0, 0, "unknown"
    for (line_number, line), (_, next_line) in pairwise([*lines, (0, "")]):
        if line.casefold() in _SECTIONS:
            if entry:
                yield _validate_entry(entry)
                entry = None
            status = _SECTIONS[line.casefold()]
            section += 1
            continue
        fragment = line
        while fragment and fragment.casefold() not in _PRESENTATION:
            # A label immediately before a date can start an account entry of its own.
            allow_label = entry is not None and not (
                fragment == line and fragment.casefold() in _LABELS and _DATE.match(next_line)
            )
            try:
                parsed = _read_field(fragment, allow_label=allow_label)
            except InputError as error:
                location = entry or _Entry(number + 1, line_number, line_number, "", status, section)
                location.end = line_number
                raise location.error(str(error)) from None
            if parsed:
                if entry is None:
                    raise _Entry(number + 1, line_number, line_number, "", status, section).error(
                        "Start the entry with a merchant or activity description."
                    )
                end, values = parsed
                entry.end = line_number
                if "activity_date" in values and "activity_date" in entry.fields:
                    raise entry.error("Ambiguous record boundaries. Include a merchant or activity description before each date.")
                entry.add_fields(**values)
                fragment = fragment[end:].lstrip(_SEPARATORS)
                continue

            activity_date = _DATE.search(fragment) or _DATE_LIKE.search(fragment)
            description = fragment[:activity_date.start()].rstrip(_SEPARATORS) if activity_date else fragment
            if not (activity_date or _DATE.match(next_line) or re.search(r"[^\W\d_]", description)):
                if entry:
                    entry.end = line_number
                    message = ("Ambiguous record boundaries. Unexpected numeric or unsupported content."
                               if fragment != line else "Unexpected numeric or unsupported content.")
                    raise entry.error(message)
                raise _Entry(number + 1, line_number, line_number, "", status, section).error(
                    "Unsupported format. Start the entry with a merchant or activity description."
                )
            if fragment != line and activity_date is None:
                raise entry.error("Unsupported format or ambiguous record boundaries after a recognized field.")
            if entry:
                yield _validate_entry(entry)
            number += 1
            entry = _Entry(number, line_number, line_number, description, status, section, inline=bool(activity_date))
            fragment = fragment[activity_date.start():] if activity_date else ""
    if entry:
        yield _validate_entry(entry)


def _matching(graph, excluded=None):
    """Find a maximum set of one-to-one summary/detail pairs."""
    pairs = {}

    def assign(summary, seen):
        for detail in graph[summary]:
            if detail in seen or (summary, detail) == excluded:
                continue
            seen.add(detail)
            if detail not in pairs or assign(pairs[detail], seen):
                pairs[detail] = summary
                return True
        return False

    for summary in graph:
        assign(summary, set())
    return pairs


def _clipboard_pairs(records):
    graph = {}
    conflicts = []
    # Consider opposite layouts only in neighboring runs within the same
    # section. The runs can include unrelated summary-only or detail-only rows.
    for _, section in groupby(range(len(records)), key=lambda i: records[i].entry.section):
        runs = [list(run) for _, run in groupby(section, key=lambda i: records[i].entry.inline)]
        for left, right in pairwise(runs):
            summaries, details = (left, right) if records[left[0]].entry.inline else (right, left)
            for summary in summaries:
                first = records[summary]
                for detail in details:
                    second = records[detail]
                    if first.row["merchant"] != second.row["merchant"]:
                        continue
                    if first.tickets and second.tickets and first.tickets != second.tickets:
                        continue
                    differences = [label for key, label in _FIELDS.items() if first.row[key] != second.row[key]]
                    if not differences:
                        graph.setdefault(summary, []).append(detail)
                    elif ("activity date" not in differences
                          or (differences == ["activity date"] and abs(summary - detail) == 1)):
                        conflicts.append((summary, detail, differences))

    pairs = _matching(graph)
    paired = pairs.keys() | pairs.values()
    # Any equally large alternative must omit at least one pair in this match.
    for detail, summary in pairs.items():
        if len(_matching(graph, excluded=(summary, detail))) == len(pairs):
            raise records[summary].entry.error(
                "Ambiguous summary/detail pairing. Paste only one display format for these entries."
            )
    for summary, detail, differences in conflicts:
        if (summary not in paired and detail not in paired) or (
            abs(summary - detail) == 1 and (summary not in paired or detail not in paired)
        ):
            other = records[detail].entry
            raise records[summary].entry.error(
                f"Conflicting summary and expanded details near line {other.start}. "
                f"Check the {', '.join(differences)} in Chase and paste the activity again."
            )
    return pairs


def parse_rewards_clipboard(text):
    if len(text) > MAX_EVIDENCE_TEXT:
        raise InputError(f"Paste up to {MAX_EVIDENCE_TEXT:,} characters of Chase rewards activity at a time.")
    records = []
    for record in _representations(text):
        records.append(record)
        if len(records) > 2 * MAX_EVIDENCE_ROWS:
            raise InputError(f"Paste up to {MAX_EVIDENCE_ROWS} Chase rewards entries at a time.")
    if not records:
        raise InputError("Paste at least one Chase rewards entry.")

    pairs = _clipboard_pairs(records)
    first_to_detail = {min(detail, summary): detail for detail, summary in pairs.items()}
    skipped = {max(detail, summary) for detail, summary in pairs.items()}
    kept = [records[first_to_detail.get(i, i)] for i in range(len(records)) if i not in skipped]
    if len(kept) > MAX_EVIDENCE_ROWS:
        raise InputError(f"Paste up to {MAX_EVIDENCE_ROWS} Chase rewards entries at a time.")
    return RewardsClipboard(
        [record.row for record in kept], [record.entry.location(record.row["description"]) for record in kept],
        len(records),
    )


def parse_rewards_text(text):
    return parse_rewards_clipboard(text).rows
