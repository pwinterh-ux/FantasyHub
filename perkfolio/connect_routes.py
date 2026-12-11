"""Authenticated manual and extension transports for the Connect import service."""
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from .services.connect_coverage import LABELS
from .services.connect_directory import checkpoints, directory

from flask import abort, g, jsonify, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError, OperationalError

from app import db
from services.csrf import csrf_token
from . import perkfolio_bp
from .importers.connect import MAX_BYTES
from .models import HouseholdCard, ImportBatch, ReviewItem, utcnow
from .routes import CSRF_KEY, _card, _household, _tolerance
from .services.imports import PREVIEW_LIFETIME
from .services import household_reset
from .services import connect_import as service
from .validation import InputError


@perkfolio_bp.post("/cards/<int:card_id>/connect/review/<int:review_id>")
def resolve_connect_review(card_id, review_id):
    card = _card(card_id, write=True)
    item = ReviewItem.query.filter_by(card_id=card.id, id=review_id, cause="import_conflict").first_or_404()
    item.resolved_at = item.resolved_at or utcnow()
    db.session.commit()
    return redirect(url_for("perkfolio.reconcile", card_id=card.id, _anchor="review"))


@perkfolio_bp.post("/households/<int:household_id>/connect")
def upload_connect(household_id):
    db.session.rollback()
    household_reset.lock_household(household_id)
    _household(household_id)
    upload = request.files.get("capture")
    if not upload:
        raise InputError("Choose a Connect JSON export.")
    batch = service.create_preview(household_id, g.perkfolio_actor, upload.stream.read(MAX_BYTES + 1))
    db.session.commit()
    return redirect(url_for("perkfolio.connect_preview", household_id=household_id, batch_id=batch.id))


@perkfolio_bp.route("/households/<int:household_id>/connect/<int:batch_id>", methods=["GET", "POST"])
def connect_preview(household_id, batch_id):
    actor = g.perkfolio_actor
    action = request.form.get("action")
    message, status = None, 200
    if request.method == "POST" and action == "confirm":
        db.session.rollback()
        try:
            service.confirm(household_id, actor, batch_id, request.form.get("signature"),
                            request.form.get("acknowledge") == "yes", tolerance=_tolerance())
            return redirect(request.path)
        except service.StalePreview as error:
            db.session.rollback()
            message, status = str(error), 409
        except (IntegrityError, OperationalError):
            db.session.rollback()
            message, status = "Confirmation could not complete. Review the current preview and try again.", 409
    if action == "map":
        db.session.rollback()
    batch = service.load_batch(household_id, actor, batch_id, lock=action == "map")
    household = _household(household_id)
    if batch.state == "confirmed":
        receipt = batch.preview.get("receipt")
        if receipt is None:
            return redirect(url_for("perkfolio.connect_preview", household_id=household_id, batch_id=batch.preview["import_id"]))
        if request.args.get("format") == "checkpoints":
            return jsonify(import_id=receipt["import_id"], imported_at=receipt["imported_at"],
                           generation=receipt.get("activity_generation", 0),
                           cards=[dict(id=c["card_id"], local_id=c.get("local_id"), checkpoints=checkpoints(receipt, c),
                                       coverage=c.get("coverage", {})) for c in receipt["cards"]])
        if request.args.get("format") == "json":
            return jsonify(receipt)
        return render_template("perkfolio/connect_receipt.html", receipt=receipt, household=household)
    cards = service.household_cards(household_id, actor)
    mappings = batch.preview["mappings"]
    if request.method == "POST" and action == "map":
        mappings = {}
        for key, value in request.form.items():
            if key.startswith("card_") and value:
                if not value.isascii() or not value.isdigit() or len(value) > 10:
                    raise InputError("Choose a household card.")
                mappings[key[5:]] = int(value)
    elif request.method == "POST" and action != "confirm":
        abort(400)
    resolved, plans, signature = service.preview(batch, cards, mappings)
    if action == "map":
        batch.preview = dict(batch.preview, mappings=mappings)
        db.session.commit()
        return redirect(request.path)
    totals = sum((p["counts"] for p in plans), Counter())
    return render_template("perkfolio/connect_preview.html", household=household, resolved=resolved, plans=plans,
                           totals=totals, signature=signature, message=message, coverage_labels=LABELS,
                           spending=sum(Decimal(p["net_spending"]) for p in plans),
                           balances={p["account_id"]: p["balance_summary"] for p in plans if p["balance_summary"]}.values(),
                           exceptions=sum(d["status"] in {"ambiguous", "rejected", "review"} for p in plans for d in p["details"]),
                           gaps=any(p["warnings"] for p in plans)), status


@perkfolio_bp.get("/api/households/<int:household_id>/connect/directory")
def connect_directory(household_id):
    return jsonify(directory(_household(household_id), g.perkfolio_actor))


@perkfolio_bp.get("/api/households/<int:household_id>/connect/session")
def connect_session(household_id):
    _household(household_id)
    return jsonify(csrf=csrf_token(CSRF_KEY))


@perkfolio_bp.post("/api/households/<int:household_id>/connect/preview")
def direct_preview(household_id):
    db.session.rollback()
    household_reset.lock_household(household_id)
    _household(household_id)
    if request.headers.get("X-Connect-Generation") != str(household_reset.generation(household_id)):
        return jsonify(error="Household activity was reset. Sync cards and review your capture."), 409
    if not request.is_json:
        abort(415)
    raw = request.get_data()
    if len(raw) > MAX_BYTES:
        abort(413)
    filename = "Perkfolio Connect direct"
    actor = g.perkfolio_actor
    batch = ImportBatch.query.join(HouseholdCard).filter(
        HouseholdCard.household_id == household_id, ImportBatch.uploaded_by == actor,
        ImportBatch.filename == filename, ImportBatch.file_hash == sha256(raw).hexdigest(),
        db.or_(db.and_(ImportBatch.state == service.DRAFT, ImportBatch.created_at > utcnow() - PREVIEW_LIFETIME),
               ImportBatch.state == "confirmed")).order_by(ImportBatch.id).first()
    if batch is None:
        batch = service.create_preview(household_id, actor, raw)
        batch.filename = filename
    path = url_for("perkfolio.connect_preview", household_id=household_id, batch_id=batch.id)
    db.session.commit()
    return jsonify(preview=path)
