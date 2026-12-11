"""Occurrence-aware comparison of CSV and Connect observations on one card."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import or_
from sqlalchemy.orm import joinedload

from ..models import CardTransaction
from ..validation import canonical_merchant, possible_display_change


def ledger_rows(card_id, rows, references):
    days = [date.fromisoformat(row["transaction_date"]) for row in rows if "transaction_date" in row]
    if not days:
        return []
    ids = [references[r["issuer_reference"]] for r in rows if r.get("issuer_reference") in references]
    return CardTransaction.query.filter(CardTransaction.card_id == card_id, or_(
        CardTransaction.transaction_date.between(min(days), max(days)), CardTransaction.id.in_(ids))
    ).options(joinedload(CardTransaction.match)).order_by(CardTransaction.id).all()


def identity(day, merchant, amount):
    return str(day), merchant, Decimal(amount)


def compatible_kind(left, right, amount):
    if left == right or "unknown" in (left, right):
        return True
    return amount > 0 and "unknown_credit" in (left, right) and {left, right} <= {
        "unknown_credit", "credit", "refund", "other", "payment", "adjustment"}


def enrichment(row, txn, csv):
    posted = date.fromisoformat(row["post_date"]) if row["post_date"] else None
    amount = Decimal(row["original_amount"])
    changes = {}
    if posted and not txn.post_date:
        changes["post_date"] = posted
    category = row["issuer_category"]
    if category and category != txn.issuer_category:
        if not txn.issuer_category or csv and txn.source_type is None:
            changes["issuer_category"] = category
        elif txn.source_type is None:
            return {}, "Issuer categories disagree."
    if csv and txn.source_type is None:
        changes.update(source_type=row["source_type"], kind=row["kind"], eligible_spend=Decimal(row["eligible_spend"]))
    elif txn.kind in {"unknown", "unknown_credit"} and row["kind"] not in {"unknown", "unknown_credit"}:
        changes.update(kind=row["kind"], eligible_spend=-amount if row["kind"] == "purchase" else Decimal(0))
    return changes, ""


def compare(rows, existing, *, csv=False, references=None):
    """Reserve stable IDs first, then consume each compatible occurrence at most once."""
    references = references or {}
    by_id = {t.id: t for t in existing}
    claimed = set()
    incoming = defaultdict(list)
    decisions = {}
    refs = Counter(r["issuer_reference"] for r in rows if r.get("issuer_reference"))
    for i, row in enumerate(rows):
        reference = row.get("issuer_reference")
        if "error" in row:
            decisions[i] = ("rejected", None, {}, row["error"])
        elif reference and refs[reference] > 1:
            decisions[i] = ("ambiguous", None, {}, "Issuer transaction ID appears more than once.")
            claimed.add(references.get(reference))
        elif reference and reference in references:
            txn = by_id.get(references[reference])
            claimed.add(references[reference])
            if (not txn or str(txn.transaction_date) != row["transaction_date"]
                    or canonical_merchant(txn.description) != canonical_merchant(row["description"])
                    or not compatible_kind(txn.kind, row["kind"], txn.original_amount)
                    or row["post_date"] and txn.post_date and row["post_date"] != str(txn.post_date)):
                decisions[i] = ("ambiguous", txn, {}, "Issuer ID conflicts with existing transaction identity.")
                continue
            changes, conflict = enrichment(row, txn, csv)
            amount = Decimal(row["original_amount"])
            if txn.original_amount != amount:
                if txn.source_type or txn.match:
                    conflict = "Amount correction conflicts with CSV or matched evidence."
                else:
                    final_kind = changes.get("kind", txn.kind)
                    changes.update(original_amount=amount, eligible_spend=-amount if final_kind == "purchase" else Decimal(0))
            status = "updated" if "original_amount" in changes else "enriched" if changes else "unchanged"
            decisions[i] = ("ambiguous" if conflict else status, txn, changes, conflict)
        else:
            incoming[identity(row["transaction_date"], canonical_merchant(row["description"]), row["original_amount"])].append(i)
    groups = defaultdict(list)
    for txn in existing:
        if txn.id not in claimed:
            groups[identity(txn.transaction_date, canonical_merchant(txn.description), txn.original_amount)].append(txn)
    bound_ids = set(references.values())
    for key, indices in incoming.items():
        remaining = groups[key]
        if csv and not any(t.source_type is None for t in remaining):
            continue
        variants = defaultdict(list)
        for i in indices:
            row = rows[i]
            variants[row["post_date"], row["kind"], row["issuer_category"], row.get("issuer_reference")].append(i)
        for (posted, kind, category, reference), indexes in sorted(variants.items(), key=lambda item: item[0][0] is None):
            candidates = [t for t in remaining if (not reference or t.id not in bound_ids)
                          and compatible_kind(t.kind, kind, key[-1])
                          and (not posted or not t.post_date or posted == str(t.post_date))]
            exact = [t for t in candidates if (str(t.post_date) if t.post_date else None, t.kind, t.issuer_category)
                     == (posted, kind, category)]
            exact_ids = {t.id for t in exact}
            preferred = exact + [t for t in candidates if t.id not in exact_ids]
            if not candidates:
                unresolved = any(not reference or t.id not in bound_ids for t in remaining)
                for i in indexes:
                    decisions[i] = (("ambiguous", None, {}, "Posting date or type conflicts with existing evidence.")
                                    if unresolved else ("new", None, {}, ""))
                continue
            consumed = set()
            for offset, i in enumerate(indexes):
                if offset >= len(preferred):
                    decisions[i] = ("new", None, {}, "")
                    continue
                txn = preferred[offset]
                changes, conflict = enrichment(rows[i], txn, csv)
                if changes or reference:
                    competes = any(other != (posted, kind, category, reference)
                                   and (not other[0] or not txn.post_date or other[0] == str(txn.post_date))
                                   and compatible_kind(other[1], txn.kind, key[-1]) for other in variants)
                    if len(candidates) > 1 or competes:
                        conflict = "Several occurrences could receive this evidence."
                if conflict:
                    decisions[i] = ("ambiguous", txn, {}, conflict)
                else:
                    consumed.add(txn.id)
                    decisions[i] = ("enriched" if changes else "unchanged", txn, changes, "")
            remaining = [t for t in remaining if t.id not in consumed]
    used = {txn.id for status, txn, _, _ in decisions.values() if txn and status != "new"}
    by_amount = defaultdict(set)
    csv_observations = set()
    for txn in existing:
        if txn.id not in used:
            amount_key = str(txn.transaction_date), txn.original_amount
            by_amount[amount_key].add(canonical_merchant(txn.description))
            if txn.source_type:
                csv_observations.add((*amount_key, txn.kind))
    for i, (status, _, _, _) in list(decisions.items()):
        if status != "new" or rows[i].get("issuer_reference"):
            continue
        row = rows[i]
        name = canonical_merchant(row["description"])
        amount_key = row["transaction_date"], Decimal(row["original_amount"])
        if (not csv and (*amount_key, row["kind"]) in csv_observations
                or any(possible_display_change(name, other) for other in by_amount[amount_key])):
            decisions[i] = ("ambiguous", None, {}, "A same-date, same-amount transaction has different merchant evidence.")
    return decisions
