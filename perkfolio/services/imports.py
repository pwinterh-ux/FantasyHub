"""Preview imports, then commit normalized rows and calculations together."""
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

from app import db
from ..models import CardTransaction, ImportBatch, utcnow
from ..validation import InputError, canonical_merchant, fingerprint
from . import connect_financial, household_reset
from .reward_engine import calculate, recalculate

PREVIEW_LIFETIME = timedelta(hours=1)
# Older releases return 410 for this state, so rollback cannot confirm a v2 preview.
PREVIEW_STATE = "preview_v2"


def cycle_close(post_date, closing_day):
    year, month = post_date.year, post_date.month
    closing = date(year, month, min(closing_day, monthrange(year, month)[1]))
    if post_date <= closing:
        return closing
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return date(year, month, min(closing_day, monthrange(year, month)[1]))


def _csv_comparison(card_id, rows):
    existing = CardTransaction.query.filter(
        CardTransaction.card_id == card_id,
        CardTransaction.transaction_date.in_({date.fromisoformat(row["transaction_date"]) for row in rows}),
    ).all()
    exact = Counter()
    dates_by_identity = defaultdict(set)
    for row in existing:
        merchant = canonical_merchant(row.description)
        txn_date, post_date = row.transaction_date.isoformat(), row.post_date.isoformat() if row.post_date else None
        amount = str(row.original_amount)
        other_type = (row.source_type or "").strip().casefold() if row.kind == "other" else None
        exact[txn_date, post_date, merchant, row.kind, amount, other_type] += 1
        dates_by_identity[txn_date, merchant, row.kind, amount].add(post_date)

    candidates = {}
    incoming = Counter()
    for row in rows:
        merchant = canonical_merchant(row["description"])
        identity = row["transaction_date"], merchant, row["kind"], row["original_amount"]
        other_type = row["source_type"].strip().casefold() if row["kind"] == "other" else None
        key = row["transaction_date"], row["post_date"], merchant, row["kind"], row["original_amount"], other_type
        incoming[key] += 1
        if incoming[key] <= exact[key]:
            candidates[row["source_row"]] = "Same normalized transaction exists"
        elif dates_by_identity[identity] - {row["post_date"]}:
            candidates[row["source_row"]] = "Same date, merchant and amount with a different post date"
        elif row["occurrence"] > 1:
            candidates[row["source_row"]] = "Identical row in this export. Review the occurrence count."
    changes = {}
    for index, (status, txn, fields, reason) in connect_financial.compare(rows, existing, csv=True).items():
        number = rows[index]["source_row"]
        if status == "enriched":
            candidates[number] = f"Enrich existing Connect transaction #{txn.id} with CSV evidence"
            changes[number] = (txn, fields)
        elif status == "ambiguous":
            candidates[number] = "Conflicting Connect evidence. " + reason
        elif status == "unchanged":
            candidates[number] = "Same normalized transaction exists"
    return candidates, changes


def duplicate_candidates(card_id, rows):
    return _csv_comparison(card_id, rows)[0]


def previous_import(card_id, file_hash):
    return ImportBatch.query.filter_by(card_id=card_id, file_hash=file_hash, state="confirmed").first()


def expire_previews(card_id):
    ImportBatch.query.filter(
        ImportBatch.card_id == card_id, ImportBatch.state.in_(("preview", PREVIEW_STATE)),
        ImportBatch.created_at <= utcnow() - PREVIEW_LIFETIME,
    ).update({"preview": None, "state": "expired"}, synchronize_session=False)


def create_preview(card, user_id, filename, file_hash, rows, mapping_version, *, source_filename, verification):
    candidates = duplicate_candidates(card.id, rows)
    batch = ImportBatch(
        card_id=card.id, uploaded_by=user_id, filename=filename, file_hash=file_hash, mapping_version=mapping_version,
        state=PREVIEW_STATE, row_count=len(rows), duplicate_count=len(candidates),
        preview=dict(generation=household_reset.generation(card.household_id), rows=rows, source_filename=source_filename, verification=verification,
                     last_four=card.last_four, owner_id=card.owner_id),
    )
    db.session.add(batch)
    return batch


def candidate_signature(candidates):
    return fingerprint(sorted(candidates.items()))


def confirm_import(card, batch, selected, allow_pre_open, seen_candidates):
    if batch.state != PREVIEW_STATE or not batch.preview or batch.created_at <= utcnow() - PREVIEW_LIFETIME:
        raise InputError("This preview expired or was discarded. Upload the file again.")
    if previous_import(card.id, batch.file_hash):
        batch.state, batch.preview = "duplicate", None
        return set()

    rows = batch.preview["rows"]
    candidates, changes = _csv_comparison(card.id, rows)
    if candidate_signature(candidates) != seen_candidates:
        raise InputError("Duplicate candidates changed. Review the updated preview before confirming.")
    if not selected or not selected.issubset({row["source_row"] for row in rows}):
        raise InputError("Select at least one row from this preview.")
    imported = [row for row in rows if row["source_row"] in selected]
    if any(date.fromisoformat(row["transaction_date"]) < card.opened_on for row in imported) and not allow_pre_open:
        raise InputError("Some selected transactions predate the account. Confirm the date override to import them.")

    if any(candidates.get(row["source_row"], "").startswith("Conflicting Connect") for row in imported):
        raise InputError("Resolve conflicting Connect occurrences before importing these CSV rows.")
    occurrences = Counter(dict(db.session.query(CardTransaction.fingerprint, db.func.max(CardTransaction.occurrence))
                               .filter(CardTransaction.card_id == card.id,
                                       CardTransaction.fingerprint.in_({row["fingerprint"] for row in imported}))
                               .group_by(CardTransaction.fingerprint).all()))
    changed_cycles = set()
    for row in imported:
        txn_date = date.fromisoformat(row["transaction_date"])
        post_date = date.fromisoformat(row["post_date"])
        closing = cycle_close(post_date, card.closing_day)
        occurrences[row["fingerprint"]] += 1
        enrichment = changes.get(row["source_row"])
        if enrichment:
            txn, fields = enrichment
            for field, value in fields.items():
                setattr(txn, field, value)
            txn.cycle_close = txn.cycle_close or closing
            changed_cycles.add(txn.cycle_close)
            txn.fingerprint, txn.occurrence = row["fingerprint"], occurrences[row["fingerprint"]]
            if txn.match:
                txn.match.post_date_difference = (txn.match.evidence.activity_date - post_date).days
            recalculate(card, txn, batch.uploaded_by)
            continue
        changed_cycles.add(closing)
        txn = CardTransaction(
            card_id=card.id, batch_id=batch.id, source_row=row["source_row"], fingerprint=row["fingerprint"],
            occurrence=occurrences[row["fingerprint"]], transaction_date=txn_date, post_date=post_date,
            cycle_close=closing, description=row["description"], merchant=row["merchant"],
            issuer_category=row["issuer_category"], source_type=row["source_type"], kind=row["kind"],
            original_amount=Decimal(row["original_amount"]), eligible_spend=Decimal(row["eligible_spend"]),
            pre_open_override=txn_date < card.opened_on,
        )
        txn.calculation = calculate(card, txn)
        db.session.add(txn)

    batch.state, batch.preview = "confirmed", None
    batch.confirmed_at = utcnow()
    batch.imported_count = len(imported)
    batch.duplicate_count = len(candidates)
    db.session.flush()
    return changed_cycles
