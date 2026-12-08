"""Authenticated Perkfolio pages and form actions."""
from collections import Counter
from datetime import timedelta
from decimal import Decimal
import re

from flask import abort, current_app, flash, g, redirect, render_template, request, url_for
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload
from werkzeug.utils import secure_filename

from app import db, login_manager
from models import User
from services.csrf import csrf_token, protect_write
from . import perkfolio_bp
from .importers.chase import MAX_BYTES, parse_activity
from .importers.chase_rewards import parse_rewards_text
from .models import (
    CardProduct, CardRuleOverride, CardTransaction, Household, HouseholdCard, HouseholdMember, HouseholdUser,
    ImportBatch, ObservedReward, ProductVersion, ReconciliationCycle, RewardAccount, RewardCalculation, RewardMatch,
    utcnow,
)
from .services import imports, reconciliation
from .services.reward_engine import CATEGORIES, COMMON_RATES, recalculate
from .validation import (
    EVIDENCE_KINDS, MAX_EVIDENCE_ROWS, MAX_EVIDENCE_TEXT, RATE, REWARD_TRANSACTION_KINDS,
    InputError, clean_text, decimal_input, iso_date, normalize_merchant, validate_reward_evidence,
)

CSRF_KEY = "perkfolio_csrf"
REWARD_PREVIEW_FIELDS = ("activity_date", "description", "kind", "amount", "points", "multiplier")
REWARD_PREVIEW_MAX_AGE = 15 * 60
ACTIVITY_KINDS = {
    "rewards": "Rewards activity — purchases and refunds", "purchase": "Purchases", "refund": "Refunds/returns",
    "payment": "Payments", "fee": "Fees", "all": "All activity",
}


@perkfolio_bp.before_request
def authorize():
    if not current_app.config["PERKFOLIO_ENABLED"]:
        abort(404)
    if not current_user.is_authenticated:
        return login_manager.unauthorized()
    if request.method == "POST":
        limit = MAX_BYTES + 16 * 1024
        request.max_content_length = min(limit, request.max_content_length or limit)
        protect_write(CSRF_KEY)
    g.perkfolio_actor = int(current_user.get_id())


@perkfolio_bp.after_request
def private_response(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@perkfolio_bp.context_processor
def template_context():
    return {"token": csrf_token(CSRF_KEY), "status_labels": reconciliation.STATUS_LABELS,
            "match_labels": reconciliation.MATCH_LABELS, "cause_labels": reconciliation.REVIEW_CAUSES,
            "reward_transaction_kinds": REWARD_TRANSACTION_KINDS}


@perkfolio_bp.app_template_filter("perkfolio_number")
def format_decimal(value):
    return f"{value:,.2f}" if value is not None else "—"


@perkfolio_bp.app_template_filter("perkfolio_rate")
def format_rate(value):
    return format(value.normalize(), "f") if value is not None else "—"


@perkfolio_bp.errorhandler(InputError)
def input_error(error):
    db.session.rollback()
    return render_template("perkfolio/error.html", message=str(error)), 400


def _field(name):
    return request.form.get(name, "").strip()


def _text(name, label, length, *, required=True):
    return clean_text(_field(name), label, length, required=required)


def _day(name):
    value = _field(name)
    if value not in {str(day) for day in range(1, 32)}:
        raise InputError("Choose a statement closing and payment due day.")
    return int(value)


def _optional_date(name):
    value = _field(name)
    return iso_date(value, name.replace("_", " ")) if value else None


def _households():
    return Household.query.join(HouseholdUser).filter(HouseholdUser.user_id == g.perkfolio_actor)


def _household(identifier):
    return _households().filter(Household.id == identifier).first_or_404()


def _membership_condition():
    return exists().where(HouseholdUser.user_id == g.perkfolio_actor,
                          HouseholdUser.household_id == HouseholdCard.household_id)


def _card(card_id, *, write=False):
    if write:
        # End the login lookup transaction before taking the write lock on MySQL.
        db.session.rollback()
        # A per-card write lock makes duplicate review, evidence assignments and cycles atomic.
        result = db.session.execute(update(HouseholdCard).where(
            HouseholdCard.id == card_id, _membership_condition()).values(last_four=HouseholdCard.last_four))
        if result.rowcount != 1:
            abort(404)
    return HouseholdCard.query.filter(HouseholdCard.id == card_id, _membership_condition()).first_or_404()


def _activity_url(card):
    return url_for("perkfolio.index", household=card.household_id, card=card.id)


def _tolerance():
    return Decimal(str(current_app.config["PERKFOLIO_REWARD_TOLERANCE"]))


def _save(message, destination):
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise InputError("This entry already exists or changed while you were editing. Refresh and try again.") from None
    flash(message, "success")
    return redirect(destination)


@perkfolio_bp.get("", strict_slashes=False)
def index():
    households = _households().order_by(Household.name, Household.id).all()
    household_id = request.args.get("household")
    card_value = request.args.get("card")
    if household_id is not None and not re.fullmatch(r"[0-9]{1,10}", household_id):
        abort(404)
    if card_value is not None and not re.fullmatch(r"[0-9]{1,10}", card_value):
        abort(404)
    card = _card(int(card_value)) if card_value is not None else None
    if household_id is not None:
        household = _household(int(household_id))
    elif card is not None:
        household = _household(card.household_id)
    else:
        household = households[0] if households else None
    if card and card.household_id != household.id:
        abort(404)
    cards = HouseholdCard.query.filter_by(household_id=household.id).order_by(HouseholdCard.id).all() if household else []
    card = card or (cards[0] if cards else None)
    if card is None:
        return render_template("perkfolio/activity.html", households=households, household=household, cards=cards)

    batches = ImportBatch.query.filter_by(card_id=card.id, state="confirmed").order_by(
        ImportBatch.confirmed_at.desc()).limit(5).all()
    transactions = CardTransaction.query.filter_by(card_id=card.id).options(
        joinedload(CardTransaction.calculation).selectinload(RewardCalculation.components),
        joinedload(CardTransaction.match).joinedload(RewardMatch.evidence),
    ).order_by(CardTransaction.transaction_date.desc(), CardTransaction.id.desc()).all()
    cycles = {cycle.closing_on: cycle for cycle in ReconciliationCycle.query.filter_by(card_id=card.id)}
    reviews = reconciliation.active_reviews(card.id)
    statuses = {row.id: reconciliation.transaction_status(row, cycles, reviews) for row in transactions}
    rewards = [row for row in transactions if row.kind in REWARD_TRANSACTION_KINDS]
    compared = [row for row in rewards if row.match]
    observed = sum((row.match.evidence.points for row in compared), Decimal("0")) if compared else None
    variance = observed - sum(row.calculation.total for row in compared) if compared else None

    status_filter = request.args.get("status", "")
    if status_filter and status_filter not in reconciliation.STATUS_LABELS:
        abort(400)
    kind_filter = request.args.get("kind", "rewards")
    if kind_filter not in ACTIVITY_KINDS:
        abort(400)
    by_kind = (rewards if kind_filter == "rewards" else transactions if kind_filter == "all"
               else [row for row in transactions if row.kind == kind_filter])
    filtered = [row for row in by_kind if not status_filter or statuses[row.id] == status_filter]
    page = request.args.get("page", 1, type=int)
    if page < 1 or page > max(1, (len(filtered) + 39) // 40):
        abort(404)
    return render_template(
        "perkfolio/activity.html", households=households, household=household, cards=cards, card=card, batches=batches,
        transactions=filtered[(page - 1) * 40:page * 40], statuses=statuses, page=page, next_page=page * 40 < len(filtered),
        status_filter=status_filter, status_counts=Counter(statuses[row.id] for row in by_kind),
        kind_filter=kind_filter, activity_kinds=ACTIVITY_KINDS, has_activity=bool(transactions),
        rewards_count=len(rewards), expected=sum((row.calculation.total for row in rewards), Decimal("0")),
        observed=observed, variance=variance,
        confirmed_count=sum(statuses[row.id] == "transaction_confirmed" for row in rewards), review_count=len(reviews),
    )


@perkfolio_bp.post("/households")
def add_household():
    household = Household(name=_text("name", "Household name", 100))
    member_name = _text("member", "Your display name", 100)
    db.session.add(household)
    db.session.flush()
    db.session.add_all([
        HouseholdUser(household_id=household.id, user_id=g.perkfolio_actor),
        HouseholdMember(household_id=household.id, name=member_name),
    ])
    return _save("Household created.", url_for("perkfolio.index", household=household.id))


@perkfolio_bp.route("/households/<int:household_id>", methods=["GET", "POST"])
def settings(household_id):
    household = _household(household_id)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "member":
            db.session.add(HouseholdMember(household_id=household.id, name=_text("name", "Member name", 100)))
        elif action == "user":
            user = User.query.filter_by(username=_text("username", "RosterDash username", 80)).first()
            if user is None:
                raise InputError("No RosterDash account has that username.")
            db.session.add(HouseholdUser(household_id=household.id, user_id=user.id))
        else:
            abort(400)
        return _save("Household access updated.", url_for("perkfolio.settings", household_id=household.id))
    return render_template("perkfolio/settings.html", household=household,
                           members=HouseholdMember.query.filter_by(household_id=household.id).order_by(
                               HouseholdMember.name).all(),
                           memberships=HouseholdUser.query.filter_by(household_id=household.id).options(
                               joinedload(HouseholdUser.user)).all())


@perkfolio_bp.route("/households/<int:household_id>/cards/new", methods=["GET", "POST"])
def add_card(household_id):
    household = _household(household_id)
    if request.method == "POST":
        owner = HouseholdMember.query.filter_by(id=request.form.get("owner", type=int),
                                               household_id=household.id).first_or_404()
        product = CardProduct.query.filter_by(id=request.form.get("product", type=int)).first_or_404()
        last_four = _field("last_four")
        if not re.fullmatch(r"[0-9]{4}", last_four):
            raise InputError("Enter exactly four digits.")
        if _field("accept_rules") != "yes":
            raise InputError("Confirm the catalog earning rules before adding the card.")
        balance = _field("balance")
        balance_as_of = _optional_date("balance_as_of")
        if bool(balance) != bool(balance_as_of):
            raise InputError("Enter the balance and its as-of date together.")
        account = RewardAccount(household_id=household.id, owner_id=owner.id, program_id=product.program_id,
                                balance=decimal_input(balance, "balance") if balance else None,
                                balance_as_of=balance_as_of)
        card = HouseholdCard(
            household_id=household.id, owner_id=owner.id, product_id=product.id, reward_account=account,
            last_four=last_four, opened_on=iso_date(_field("opened_on"), "account start"),
            closing_day=_day("closing_day"), due_day=_day("due_day"),
            product_started_on=_optional_date("product_started_on"), reward_enrolled_on=_optional_date("reward_enrolled_on"),
            anniversary_on=_optional_date("anniversary_on"), fee_posted_on=_optional_date("fee_posted_on"),
            welcome_offer=_text("welcome_offer", "Accepted welcome offer", 255, required=False) or None,
        )
        db.session.add(card)
        try:
            db.session.flush()
        except IntegrityError:
            raise InputError("This card is already in the household.") from None
        return _save("Card added.", _activity_url(card))
    products = CardProduct.query.order_by(CardProduct.name).all()
    versions = ProductVersion.query.order_by(ProductVersion.effective_from.desc()).all()
    return render_template("perkfolio/card_form.html", household=household, products=products, versions=versions,
                           members=HouseholdMember.query.filter_by(household_id=household.id).order_by(
                               HouseholdMember.name).all())


@perkfolio_bp.route("/cards/<int:card_id>/rules", methods=["GET", "POST"])
def card_rules(card_id):
    card = _card(card_id, write=request.method == "POST")
    if request.method == "POST":
        merchant = normalize_merchant(_text("merchant", "Merchant", 150))
        if not merchant or len(merchant) > 255:
            raise InputError("Enter a recognizable merchant.")
        category = _field("category")
        if category not in CATEGORIES:
            raise InputError("Select a controlled category or the custom category option.")
        custom_category = _text("custom_category", "Custom category", 80) if category == "custom" else None
        rate = _field("rate")
        if rate not in (*COMMON_RATES, "custom"):
            raise InputError("Select a common rate or the custom rate option.")
        multiplier = decimal_input(_field("custom_rate") if rate == "custom" else rate, "total multiplier", RATE)
        if not Decimal("0") <= multiplier <= Decimal("50"):
            raise InputError("Use an earning rate between 0× and 50×.")
        start = iso_date(_field("effective_from"), "effective date")
        end = _optional_date("effective_through")
        if end and end < start:
            raise InputError("The end date must follow the start date.")
        db.session.add(CardRuleOverride(card_id=card.id, merchant=merchant, category=category,
                                        custom_category=custom_category, total_multiplier=multiplier,
                                        effective_from=start, effective_through=end))
        return _save("Earning override saved for future calculations.", url_for("perkfolio.card_rules", card_id=card.id))
    overrides = CardRuleOverride.query.filter_by(card_id=card.id).order_by(CardRuleOverride.effective_from.desc()).all()
    versions = ProductVersion.query.filter_by(product_id=card.product_id).order_by(
        ProductVersion.effective_from.desc()).all()
    return render_template("perkfolio/rules.html", card=card, categories=CATEGORIES, rates=COMMON_RATES,
                           overrides=overrides, versions=versions)


@perkfolio_bp.route("/cards/<int:card_id>/import", methods=["GET", "POST"])
def import_activity(card_id):
    card = _card(card_id, write=request.method == "POST")
    if request.method == "GET":
        return render_template("perkfolio/import.html", card=card)

    upload = request.files.get("activity")
    if not upload:
        raise InputError("Choose a Chase activity CSV.")
    try:
        filename = clean_text(upload.filename, "Filename", 160)
        if not filename.lower().endswith(".csv"):
            raise InputError("Choose a .csv file.")
        filename = secure_filename(filename)
        if not filename.lower().endswith(".csv"):
            raise InputError("Choose a .csv file with a valid filename.")
        file_hash, rows = parse_activity(upload.stream.read(MAX_BYTES + 1), card.last_four)
    finally:
        upload.close()

    imports.expire_previews(card.id)
    if batch := imports.previous_import(card.id, file_hash):
        return _save(f"This file was already imported ({batch.imported_count} rows).", _activity_url(card))
    batch = imports.create_preview(card, g.perkfolio_actor, filename, file_hash, rows)
    db.session.flush()
    return _save("Review the normalized rows before importing.", url_for("perkfolio.preview", card_id=card.id,
                                                                       batch_id=batch.id))


@perkfolio_bp.route("/cards/<int:card_id>/import/<int:batch_id>", methods=["GET", "POST"])
def preview(card_id, batch_id):
    card = _card(card_id, write=request.method == "POST")
    batch = ImportBatch.query.filter_by(id=batch_id, card_id=card.id, uploaded_by=g.perkfolio_actor).first_or_404()
    if batch.state in {"confirmed", "duplicate"}:
        return redirect(_activity_url(card))
    if batch.state != "preview" or batch.created_at <= utcnow() - imports.PREVIEW_LIFETIME:
        abort(410)
    candidates = imports.duplicate_candidates(card.id, batch.preview)
    if request.method == "POST":
        if _field("action") == "cancel":
            batch.state, batch.preview = "cancelled", None
            return _save("Preview discarded.", _activity_url(card))
        if _field("action") != "confirm":
            abort(400)
        try:
            selected = {int(row) for row in request.form.getlist("rows")}
            changed_cycles = imports.confirm_import(card, batch, selected, _field("pre_open") == "yes",
                                                    _field("candidates"))
        except InputError as error:
            return _show_preview(card, batch, candidates, error=str(error)), 400
        except ValueError:
            abort(400)
        if changed_cycles:
            reconciliation.reconcile_matches(card, _tolerance())
            reconciliation.refresh_cycles(card, changed_cycles)
        message = f"Imported {batch.imported_count} rows." if changed_cycles else "This file was already imported."
        return _save(message, _activity_url(card))
    return _show_preview(card, batch, candidates)


def _show_preview(card, batch, candidates, error=None):
    return render_template("perkfolio/preview.html", card=card, batch=batch, candidates=candidates,
                           candidate_signature=imports.candidate_signature(candidates), error=error,
                           counts=Counter(row["kind"] for row in batch.preview))


def _reward_preview_serializer(card_id):
    return URLSafeTimedSerializer(current_app.secret_key, salt=f"perkfolio.chase-rewards:{g.perkfolio_actor}:{card_id}")


@perkfolio_bp.post("/cards/<int:card_id>/reconcile/preview")
def preview_rewards(card_id):
    card = _card(card_id)
    try:
        rows = parse_rewards_text(request.form.get("rewards_text", ""))
    except InputError as error:
        return _show_reconcile(card, paste_error=str(error)), 400
    fields = [[str(row[key]) if row[key] is not None else "" for key in REWARD_PREVIEW_FIELDS] for row in rows]
    return render_template(
        "perkfolio/rewards_preview.html", card=card, rows=reconciliation.preview_evidence(card, rows, _tolerance()),
        preview_token=_reward_preview_serializer(card.id).dumps(fields), evidence_kinds=EVIDENCE_KINDS,
    )


def _confirm_rewards(card):
    try:
        fields = _reward_preview_serializer(card.id).loads(_field("preview_token"), max_age=REWARD_PREVIEW_MAX_AGE)
    except BadData:
        raise InputError("Preview the Chase rewards activity again before importing.") from None
    if not 1 <= len(fields) <= MAX_EVIDENCE_ROWS:
        raise InputError("Preview the Chase rewards activity again before importing.")
    rows = [validate_reward_evidence(*row, require_amount=True) for row in fields]
    added = reconciliation.add_evidence(card, g.perkfolio_actor, rows, source="chase_rewards_text")
    matches = reconciliation.reconcile_matches(card, _tolerance())
    matched = sum(matches[entry].transaction is not None for entry in added if entry in matches)
    account_activity = sum(entry.kind not in REWARD_TRANSACTION_KINDS for entry in added)
    unmatched = len(added) - matched - account_activity
    duplicate = len(rows) - len(added)
    message = (f"Added {len(added)} · {duplicate} duplicate · {matched} matched · "
               f"{unmatched} unmatched · {account_activity} account activity")
    return _save(message, url_for("perkfolio.reconcile", card_id=card.id, _anchor="matches"))


@perkfolio_bp.route("/cards/<int:card_id>/reconcile", methods=["GET", "POST"])
def reconcile(card_id):
    card = _card(card_id, write=request.method == "POST")
    if request.method == "POST":
        action = _field("action")
        if action == "confirm_rewards":
            return _confirm_rewards(card)
        elif action == "evidence":
            added = reconciliation.add_evidence(card, g.perkfolio_actor,
                                                reconciliation.parse_evidence(request.form.get("evidence", "")))
            reconciliation.reconcile_matches(card, _tolerance())
            message = f"Saved {len(added)} evidence rows."
        elif action == "statement":
            observed = {}
            for key, label in reconciliation.BUCKETS.items():
                value = _field(key)
                if value or key == "total":
                    observed[key] = decimal_input(value, label)
            cause = _field("cause")
            if cause not in reconciliation.REVIEW_CAUSES:
                raise InputError("Choose a likely cause for any statement difference.")
            tolerance = decimal_input(_field("tolerance"), "rounding tolerance") if _field("tolerance") else _tolerance()
            if not Decimal("0") <= tolerance <= Decimal("10"):
                raise InputError("The rounding tolerance must be between 0 and 10 points.")
            reconciliation.reconcile_cycle(card, iso_date(_field("closing"), "statement close"), observed,
                                           tolerance, g.perkfolio_actor, cause)
            message = "Statement evidence saved."
        else:
            abort(400)
        return _save(message, url_for("perkfolio.reconcile", card_id=card.id))

    return _show_reconcile(card)


def _show_reconcile(card, paste_error=None):
    evidence = ObservedReward.query.filter_by(card_id=card.id).options(
        joinedload(ObservedReward.match).joinedload(RewardMatch.transaction).joinedload(CardTransaction.calculation),
    ).order_by(ObservedReward.activity_date.desc(), ObservedReward.id.desc()).all()
    cycles = ReconciliationCycle.query.filter_by(card_id=card.id).options(
        selectinload(ReconciliationCycle.buckets)).order_by(ReconciliationCycle.closing_on.desc()).all()
    closing = request.args.get("closing")
    selected = next((cycle for cycle in cycles if cycle.closing_on.isoformat() == closing), None)
    prefill = {bucket.kind: bucket.observed for bucket in selected.buckets} if selected else {}
    return render_template("perkfolio/reconcile.html", card=card, evidence=evidence,
                           reviews=reconciliation.active_reviews(card.id), cycles=cycles, selected=selected, prefill=prefill,
                           statement_buckets=reconciliation.BUCKETS, evidence_kinds=EVIDENCE_KINDS,
                           default_tolerance=_tolerance(), paste_error=paste_error, max_evidence_text=MAX_EVIDENCE_TEXT)


@perkfolio_bp.route("/cards/<int:card_id>/evidence/<int:evidence_id>/match", methods=["GET", "POST"])
def match(card_id, evidence_id):
    card = _card(card_id, write=request.method == "POST")
    evidence = ObservedReward.query.filter_by(card_id=card.id, id=evidence_id).first_or_404()
    transaction_evidence = evidence.kind in REWARD_TRANSACTION_KINDS
    if request.method == "POST":
        action = _field("action")
        if action == "withdraw" and not evidence.withdrawn_at:
            reconciliation.withdraw_evidence(evidence, g.perkfolio_actor, _text("reason", "Reason", 255))
        elif action == "restore" and evidence.withdrawn_at:
            evidence.withdrawn_at, evidence.withdrawn_by, evidence.withdrawal_reason = None, None, None
        elif action == "clear" and transaction_evidence and not evidence.withdrawn_at:
            reconciliation.clear_manual_match(evidence)
        elif action == "match" and transaction_evidence and not evidence.withdrawn_at:
            txn_id = request.form.get("transaction_id", type=int) or request.form.get("candidate", type=int)
            transaction = CardTransaction.query.filter_by(card_id=card.id, id=txn_id).first_or_404()
            reconciliation.manual_match(evidence, transaction, g.perkfolio_actor, _text("reason", "Reason", 255))
        else:
            abort(400)
        reconciliation.reconcile_matches(card, _tolerance())
        return _save("Reward evidence updated.", url_for("perkfolio.reconcile", card_id=card.id))

    nearby = []
    if transaction_evidence and not evidence.withdrawn_at:
        nearby = CardTransaction.query.filter(
            CardTransaction.card_id == card.id, CardTransaction.kind == evidence.kind,
            CardTransaction.transaction_date.between(evidence.activity_date - timedelta(days=7),
                                                    evidence.activity_date + timedelta(days=7)),
        ).options(joinedload(CardTransaction.match)).order_by(CardTransaction.transaction_date, CardTransaction.id).all()
    return render_template("perkfolio/match.html", card=card, evidence=evidence, nearby=nearby, transaction_evidence=transaction_evidence)


@perkfolio_bp.post("/cards/<int:card_id>/transactions/<int:transaction_id>/recalculate")
def recalculate_transaction(card_id, transaction_id):
    card = _card(card_id, write=True)
    transaction = CardTransaction.query.filter_by(id=transaction_id, card_id=card.id).first_or_404()
    if transaction.kind not in REWARD_TRANSACTION_KINDS:
        abort(404)
    recalculate(card, transaction, g.perkfolio_actor)
    reconciliation.reconcile_matches(card, _tolerance())
    reconciliation.refresh_cycles(card, {transaction.cycle_close})
    return _save("Transaction rewards recalculated.", _activity_url(card))
