"""Manual transport for the Connect import service."""
from collections import Counter
from decimal import Decimal
from .services.connect_coverage import LABELS

from flask import abort, g, jsonify, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError, OperationalError

from app import db
from . import perkfolio_bp
from .importers.connect import MAX_BYTES
from .models import ReviewItem, utcnow
from .routes import _card, _household, _tolerance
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
