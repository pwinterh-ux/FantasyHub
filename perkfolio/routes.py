"""Authenticated Perkfolio pages and form actions."""
from collections import Counter
from contextlib import closing
from datetime import date
from decimal import Decimal
import re

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, contains_eager, joinedload, selectinload
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

from app import db, login_manager
from models import User
from services.csrf import csrf_token, protect_write
from . import perkfolio_bp
from .importers.connect import MAX_BYTES as MAX_CONNECT_BYTES
from .importers.registry import MAX_CSV_BYTES, adapters_for, validate_reward_unit
from .models import (
    CardProduct, CardRuleOverride, CardTransaction, Household, HouseholdCard, HouseholdMember, HouseholdUser,
    ImportBatch, ObservedReward, ProductVersion, ReconciliationCycle, RewardAccount, RewardMatch,
    utcnow,
)
from .models import HouseholdActivityControl
from .services import household_reset
from .navigation import navigation
from .services import activity, discrepancies, imports, overview as portfolio, reconciliation, reward_accounts, rule_review
from .services.reward_engine import CATEGORIES, COMMON_RATES, recalculate
from .validation import (
    EVIDENCE_KINDS, MAX_EVIDENCE_ROWS, MAX_EVIDENCE_TEXT, RATE, REWARD_TRANSACTION_KINDS,
    InputError, clean_text, decimal_input, fingerprint, iso_date, normalize_merchant, redact_airline_ticket,
    validate_reward_evidence,
)

CSRF_KEY = "perkfolio_csrf"
REWARD_PREVIEW_FIELDS = ("activity_date", "description", "kind", "amount", "points", "multiplier", "posting_status", "unit")
REWARD_PREVIEW_MAX_AGE = 15 * 60
REWARD_PREVIEW_MATCH_REASON = "Confirmed during rewards import preview."
ACTIVITY_PAGE_SIZE = 40
LEGACY_ACTIVITY_ARGS = {"household", "card", "owner", "program", "kind", "status", "page"}
PAGE_ERRORS = {
    400: ("Check your request", "The request could not be processed. Check the filters or return to your overview."),
    403: ("Request blocked", "Reload the page and try again."),
    404: ("Page unavailable", "This page could not be found in your portfolio."),
}


@perkfolio_bp.before_request
def authorize():
    if not current_app.config["PERKFOLIO_ENABLED"]:
        abort(404)
    if not current_user.is_authenticated:
        return login_manager.unauthorized()
    g.perkfolio_actor = int(current_user.get_id())
    if request.method == "POST":
        limit = (MAX_CONNECT_BYTES if request.endpoint in {"perkfolio.upload_connect", "perkfolio.direct_preview"} else MAX_CSV_BYTES) + 16 * 1024
        request.max_content_length = min(limit, request.max_content_length or limit)
        protect_write(CSRF_KEY)


@perkfolio_bp.after_request
def private_response(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@perkfolio_bp.context_processor
def template_context():
    return {"token": csrf_token(CSRF_KEY), "pf_navigation": navigation,
            "status_labels": reconciliation.STATUS_LABELS,
            "match_labels": reconciliation.MATCH_LABELS,
            "cause_labels": reconciliation.REVIEW_CAUSES | discrepancies.CAUSE_LABELS,
            "reward_transaction_kinds": REWARD_TRANSACTION_KINDS, "evidence_kinds": EVIDENCE_KINDS}


@perkfolio_bp.app_template_filter("perkfolio_number")
def format_decimal(value):
    return f"{value:,.2f}" if value is not None else "—"


@perkfolio_bp.app_template_filter("perkfolio_rate")
def format_rate(value):
    return format(value.normalize(), "f") if value is not None else "—"


perkfolio_bp.add_app_template_filter(redact_airline_ticket, "perkfolio_mask_ticket")


@perkfolio_bp.errorhandler(InputError)
def input_error(error):
    db.session.rollback()
    if request.path.startswith("/perkfolio/api/"):
        return jsonify(error=str(error)), 409 if isinstance(error, rule_review.StaleImpact) else 400
    return render_template("perkfolio/error.html", message=str(error)), 400


@perkfolio_bp.errorhandler(400)
@perkfolio_bp.errorhandler(403)
@perkfolio_bp.errorhandler(404)
def page_error(error):
    if not getattr(g, "perkfolio_actor", None) or request.path.startswith("/perkfolio/api/"):
        return error
    title, message = PAGE_ERRORS[error.code]
    return render_template("perkfolio/error.html", title=title, message=message), error.code


@perkfolio_bp.app_template_filter("perkfolio_date")
def format_date(value):
    return f"{value:%b} {value.day}, {value.year}"


@perkfolio_bp.app_template_filter("perkfolio_money")
def format_money(value, signed=False):
    prefix = "−" if value < 0 else "+" if signed and value > 0 else ""
    return f"{prefix}${abs(value):,.2f}"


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


def _activity_id(name):
    value = request.args.get(name, "")
    if value and not re.fullmatch(r"[0-9]{1,10}", value):
        abort(404)
    return int(value) if value else None


def _household_cards(household_id):
    return HouseholdCard.query.filter_by(household_id=household_id).join(CardProduct).join(HouseholdMember).options(
        contains_eager(HouseholdCard.owner), contains_eager(HouseholdCard.product).joinedload(CardProduct.program),
    ).order_by(CardProduct.issuer, CardProduct.name, HouseholdMember.name, HouseholdCard.last_four, HouseholdCard.id)


def _selected_household(household_id):
    households = _households().order_by(Household.name, Household.id).all()
    if household_id is None:
        return households, next(iter(households), None)
    household = next((item for item in households if item.id == household_id), None)
    if household is None:
        abort(404)
    return households, household


def _portfolio_scope():
    households, household = _selected_household(_activity_id("household"))
    members = _card_members(household.id).all() if household else []
    owner_id = _activity_id("owner")
    owner = next((member for member in members if member.id == owner_id), None)
    if owner_id is not None and owner is None:
        abort(404)
    return households, household, members, owner


def _portfolio_cards(household, owner):
    if household is None:
        return []
    query = _household_cards(household.id)
    return query.filter(HouseholdCard.owner_id == owner.id).all() if owner else query.all()


@perkfolio_bp.get("", strict_slashes=False)
def index():
    if LEGACY_ACTIVITY_ARGS.intersection(request.args):
        return activity_page()
    return overview()


@perkfolio_bp.get("/overview")
def overview():
    households, household, members, owner = _portfolio_scope()
    cards = _portfolio_cards(household, owner)
    today = date.today()
    data = portfolio.build(cards, today)
    return render_template(
        "perkfolio/overview.html", households=households, household=household, members=members, owner=owner,
        cards=cards, cards_by_id={card.id: card for card in cards}, overview=data, today=today,
        balance_max_age=portfolio.BALANCE_MAX_AGE,
    )


@perkfolio_bp.get("/rewards")
def rewards():
    households, household, _, owner = _portfolio_scope()
    cards = _portfolio_cards(household, owner)
    balances = portfolio.current_balances(cards, date.today())
    return render_template("perkfolio/rewards.html", households=households, household=household, owner=owner,
                           programs=portfolio.group_balances(cards, balances), balance_max_age=portfolio.BALANCE_MAX_AGE)


@perkfolio_bp.route("/cards/<int:card_id>/reward-balance", methods=["GET", "POST"])
def record_reward_balance(card_id):
    card = _card(card_id, write=request.method == "POST")
    error = None
    values = {}
    if request.method == "POST":
        values = {field: _field(field) for field in ("balance", "observed_on", "scope")}
        try:
            account = reward_accounts.account_for_card(card)
            reward_accounts.record_balance(
                account, decimal_input(values["balance"], "issuer balance"),
                iso_date(values["observed_on"], "balance date"), values["scope"], g.perkfolio_actor,
            )
            return _save("Reward balance recorded.", url_for("perkfolio.rewards", household=card.household_id))
        except InputError as problem:
            db.session.rollback()
            error = str(problem)
    current = portfolio.current_balances([card], date.today()).get(card.id)
    return render_template("perkfolio/reward_balance.html", card=card, values=values, current=current,
                           scopes=sorted(reward_accounts.SCOPES), error=error), 400 if error else 200


@perkfolio_bp.get("/imports")
def imports_review():
    households, household, _, owner = _portfolio_scope()
    cards = _portfolio_cards(household, owner)
    return render_template("perkfolio/imports_review.html", households=households, household=household, owner=owner,
                           cards=cards, freshness=portfolio.card_freshness(cards), unmatched=portfolio.unmatched_evidence(cards),
                           importers={card.id: adapters_for(card.product) for card in cards})


@perkfolio_bp.get("/cards")
def cards():
    households, household = _selected_household(_activity_id("household"))
    entries = []
    if household:
        recent = aliased(ImportBatch)
        latest_id = select(recent.id).where(
            recent.card_id == HouseholdCard.id, recent.state == "confirmed",
        ).order_by(recent.confirmed_at.desc(), recent.id.desc()).limit(1).correlate(HouseholdCard).scalar_subquery()
        entries = _household_cards(household.id).outerjoin(
            ImportBatch, ImportBatch.id == latest_id,
        ).add_entity(ImportBatch).all()
    return render_template("perkfolio/cards.html", household=household, households=households, entries=entries,
                           importers={card.id: adapters_for(card.product) for card, _ in entries},
                           balances=portfolio.current_balances([card for card, _ in entries], date.today()))


@perkfolio_bp.get("/activity")
def activity_page():
    household_id, card_id, owner_id = (_activity_id(key) for key in ("household", "card", "owner"))
    if household_id is None and card_id is not None:
        household_id = _card(card_id).household_id
    households, household = _selected_household(household_id)
    if household is None:
        return render_template("perkfolio/activity.html", households=households, household=None,
                               nav_endpoint="perkfolio.activity_page")

    cards = _household_cards(household.id).all()
    members = HouseholdMember.query.filter_by(household_id=household.id).order_by(HouseholdMember.name).all()
    cards_by_id = {item.id: item for item in cards}
    if (card_id is not None and card_id not in cards_by_id) or (
            owner_id is not None and owner_id not in {member.id for member in members}):
        abort(404)
    card = cards_by_id.get(card_id)
    programs_by_code = {item.product.program.code: item.product.program for item in cards}
    program_filter = request.args.get("program", "")
    status_filter = request.args.get("status", "")
    kind_filter = request.args.get("kind", "rewards")
    if ((program_filter and program_filter not in programs_by_code)
            or (status_filter and status_filter not in activity.STATUS_LABELS)
            or kind_filter not in activity.ACTIVITY_KINDS):
        abort(400)

    selected_cards = [
        item for item in cards if (card_id is None or item.id == card_id)
        and (owner_id is None or item.owner_id == owner_id)
        and (not program_filter or item.product.program.code == program_filter)
    ]
    rows, summaries = activity.household_activity(selected_cards, kind_filter, status_filter)
    page = request.args.get("page", 1, type=int)
    start = (page - 1) * ACTIVITY_PAGE_SIZE
    end = start + ACTIVITY_PAGE_SIZE
    if page < 1 or (page > 1 and start >= len(rows)):
        abort(404)

    batches = []
    if card:
        batches = ImportBatch.query.filter_by(card_id=card.id, state="confirmed").order_by(
            ImportBatch.confirmed_at.desc(), ImportBatch.id.desc()).limit(5).all()
    filters = dict(household=household.id, card=card_id, owner=owner_id, program=program_filter or None,
                   kind=kind_filter, status=status_filter or None)
    return render_template(
        "perkfolio/activity.html", households=households, household=household, cards=cards, card=card, members=members,
        programs=sorted(programs_by_code.values(), key=lambda program: program.name), batches=batches,
        rows=rows[start:end], summaries=summaries, page=page, next_page=end < len(rows), filters=filters,
        activity_kinds=activity.ACTIVITY_KINDS, activity_statuses=activity.STATUS_LABELS,
        nav_endpoint="perkfolio.activity_page",
    )


@perkfolio_bp.post("/households")
def add_household():
    household = Household(name=_text("name", "Household name", 100))
    member_name = _text("member", "Your display name", 100)
    db.session.add(household)
    db.session.flush()
    db.session.add_all([
        HouseholdActivityControl(household_id=household.id, administrator_id=g.perkfolio_actor),
        HouseholdUser(household_id=household.id, user_id=g.perkfolio_actor),
        HouseholdMember(household_id=household.id, name=member_name),
    ])
    return _save("Household created.", url_for("perkfolio.overview", household=household.id))


@perkfolio_bp.route("/households/<int:household_id>", methods=["GET", "POST"])
def settings(household_id):
    household = _household(household_id)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "reset_activity":
            if request.form.get("confirmation") != "RESET":
                raise InputError("Type RESET to clear household activity.")
            actor_id = g.perkfolio_actor
            db.session.rollback()
            try:
                with db.session.begin():
                    household_reset.reset(household_id, actor_id)
            except PermissionError:
                abort(403)
            flash("Household activity cleared.", "success")
            return redirect(url_for("perkfolio.settings", household_id=household_id))
        if action == "member":
            db.session.add(HouseholdMember(household_id=household.id, name=_text("name", "Member name", 100)))
        elif action == "user":
            user = User.query.filter_by(username=_text("username", "RosterDash username", 80)).first()
            if user is None:
                raise InputError("No RosterDash account has that username.")
            if (db.session.get(HouseholdActivityControl, household.id) is None
                    and HouseholdUser.query.filter_by(household_id=household.id).count() == 1):
                db.session.add(HouseholdActivityControl(household_id=household.id, administrator_id=g.perkfolio_actor))
            db.session.add(HouseholdUser(household_id=household.id, user_id=user.id))
        else:
            abort(400)
        return _save("Household access updated.", url_for("perkfolio.settings", household_id=household.id))
    return render_template("perkfolio/settings.html", household=household,
                           may_reset=household_reset.may_reset(household.id, current_user),
                           activity_counts=household_reset.activity_counts(household.id),
                           members=HouseholdMember.query.filter_by(household_id=household.id).order_by(
                               HouseholdMember.name).all(),
                           memberships=HouseholdUser.query.filter_by(household_id=household.id).options(
                               joinedload(HouseholdUser.user)).all())


def _card_members(household_id):
    return HouseholdMember.query.filter_by(household_id=household_id).order_by(HouseholdMember.name)


def _card_details(household_id):
    owner = _card_members(household_id).filter_by(id=request.form.get("owner", type=int)).first_or_404()
    last_four = _field("last_four")
    if not re.fullmatch(r"[0-9]{4}", last_four):
        raise InputError("Enter exactly four digits.")
    balance = _field("balance")
    balance_as_of = _optional_date("balance_as_of")
    if bool(balance) != bool(balance_as_of):
        raise InputError("Enter the balance and its as-of date together.")
    card_fields = dict(
        owner_id=owner.id, last_four=last_four, opened_on=iso_date(_field("opened_on"), "account start"),
        closing_day=_day("closing_day"), due_day=_day("due_day"),
        product_started_on=_optional_date("product_started_on"), reward_enrolled_on=_optional_date("reward_enrolled_on"),
        anniversary_on=_optional_date("anniversary_on"), fee_posted_on=_optional_date("fee_posted_on"),
        welcome_offer=_text("welcome_offer", "Accepted welcome offer", 255, required=False) or None,
    )
    account_fields = dict(balance=decimal_input(balance, "balance") if balance else None, balance_as_of=balance_as_of)
    return card_fields, account_fields


@perkfolio_bp.route("/households/<int:household_id>/cards/new", methods=["GET", "POST"])
def add_card(household_id):
    household = _household(household_id)
    if request.method == "POST":
        product = CardProduct.query.filter_by(id=request.form.get("product", type=int)).first_or_404()
        if not adapters_for(product):
            abort(404)
        if _field("accept_rules") != "yes":
            raise InputError("Confirm the catalog earning rules before adding the card.")
        fields, account_fields = _card_details(household.id)
        account = RewardAccount(household_id=household.id, owner_id=fields["owner_id"], program_id=product.program_id,
                                **account_fields)
        card = HouseholdCard(household_id=household.id, product_id=product.id, reward_account=account, **fields)
        db.session.add(card)
        try:
            db.session.flush()
        except IntegrityError:
            raise InputError("This card is already in the household.") from None
        if account.balance is not None:
            reward_accounts.record_balance(account, account.balance, account.balance_as_of, "unspecified",
                                           g.perkfolio_actor, source="legacy_saved")
        return _save("Card added.", _activity_url(card))
    catalog = CardProduct.query.options(joinedload(CardProduct.program)).order_by(CardProduct.issuer, CardProduct.name)
    products, adapters = [], {}
    for product in catalog:
        if adapter := adapters_for(product):
            products.append(product)
            adapters[product.id] = adapter
    today = date.today()
    versions, upcoming = {}, {}
    for version in ProductVersion.query.options(selectinload(ProductVersion.rules)).order_by(
            ProductVersion.effective_from.desc()):
        if version.effective_from > today:
            upcoming[version.product_id] = version
        elif version.effective_through is None or version.effective_through >= today:
            versions.setdefault(version.product_id, version)
    versions = {**upcoming, **versions}
    return render_template("perkfolio/card_form.html", household=household, products=products, versions=versions,
                           adapters=adapters,
                           members=_card_members(household.id).all())


@perkfolio_bp.route("/cards/<int:card_id>/edit", methods=["GET", "POST"])
def edit_card(card_id):
    card = _card(card_id, write=request.method == "POST")
    has_imports = ImportBatch.query.filter_by(card_id=card.id, state="confirmed").first() is not None
    if request.method == "GET":
        return render_template("perkfolio/edit_card.html", card=card, has_imports=has_imports,
                               members=_card_members(card.household_id).all())

    values, error = {}, None
    try:
        fields, account_fields = _card_details(card.household_id)
        values = {**fields, **account_fields}
        if has_imports and fields["last_four"] != card.last_four and _field("confirm_last_four") != "yes":
            raise InputError("Confirm the last-four change before saving. Future CSV imports will use the new digits.")
        actual_account = reward_accounts.account_for_card(card, lock=True)
        shared = actual_account.id != card.reward_account_id or reward_accounts.cards_feeding(actual_account).count() > 1
        balance_changed = any(getattr(card.reward_account, key) != value for key, value in account_fields.items())
        if shared and (fields["owner_id"] != card.owner_id or balance_changed):
            raise InputError("Use the shared rewards account to record balances. Its cards must keep the same owner.")
        for field, value in fields.items():
            setattr(card, field, value)
        for field, value in account_fields.items():
            setattr(card.reward_account, field, value)
        card.reward_account.owner_id = fields["owner_id"]
        if balance_changed and account_fields["balance"] is not None:
            reward_accounts.record_balance(card.reward_account, account_fields["balance"], account_fields["balance_as_of"],
                                           "unspecified", g.perkfolio_actor, source="legacy_saved")
        db.session.flush()
        return _save("Card details saved.", _activity_url(card))
    except IntegrityError:
        error = "This owner already has this card product with those last four digits."
    except InputError as problem:
        error = str(problem)

    db.session.rollback()
    return render_template("perkfolio/edit_card.html", card=card, has_imports=has_imports, values=values, error=error,
                           members=_card_members(card.household_id).all()), 400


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
        rule_review.check_manual_override(card, merchant, start, end)
        db.session.add(CardRuleOverride(card_id=card.id, merchant=merchant, category=category,
                                        custom_category=custom_category, total_multiplier=multiplier,
                                        effective_from=start, effective_through=end))
        return _save("Earning override saved for future calculations.", url_for("perkfolio.card_rules", card_id=card.id))
    overrides = CardRuleOverride.query.filter_by(card_id=card.id).order_by(CardRuleOverride.effective_from.desc()).all()
    versions = ProductVersion.query.filter_by(product_id=card.product_id).order_by(
        ProductVersion.effective_from.desc()).all()
    return render_template("perkfolio/rules.html", card=card, categories=CATEGORIES, rates=COMMON_RATES,
                           overrides=overrides, versions=versions)


def _show_import(card, *, error=None, status=200):
    adapter = adapters_for(card.product)
    if not adapter:
        abort(404)
    return render_template("perkfolio/import.html", card=card, adapter=adapter, error=error), status


@perkfolio_bp.errorhandler(RequestEntityTooLarge)
def upload_too_large(error):
    if request.endpoint == "perkfolio.import_activity":
        return _show_import(_card(request.view_args["card_id"]), error="The activity CSV must be 512 KB or smaller.",
                            status=413)
    return error


@perkfolio_bp.route("/cards/<int:card_id>/import", methods=["GET", "POST"])
def import_activity(card_id):
    card = _card(card_id, write=request.method == "POST")
    adapter = adapters_for(card.product)
    if not adapter:
        abort(404)
    if request.method == "GET":
        return _show_import(card)

    try:
        upload = request.files.get("activity")
        if not upload:
            raise InputError(f"Choose a {adapter.transaction_label}.")
        with closing(upload):
            basename = upload.filename.replace("\\", "/").rsplit("/", 1)[-1]
            source_filename = clean_text(basename, "Filename", 160, preserve=True)
            if not source_filename.lower().endswith(".csv"):
                raise InputError("Choose a .csv file.")
            filename = secure_filename(source_filename)
            if not filename.lower().endswith(".csv"):
                raise InputError("Choose a .csv file with a valid filename.")
            file_hash, rows, verification = adapter.parse_csv(
                upload.stream.read(adapter.max_csv_bytes + 1), card.last_four, source_filename,
            )
    except InputError as error:
        db.session.rollback()
        return _show_import(card, error=str(error), status=400)

    imports.expire_previews(card.id)
    if batch := imports.previous_import(card.id, file_hash):
        return _save(f"This file was already imported ({batch.imported_count} rows).", _activity_url(card))
    batch = imports.create_preview(card, g.perkfolio_actor, filename, file_hash, rows, adapter.mapping_version,
                                   source_filename=source_filename, verification=verification)
    db.session.flush()
    return _save("Review the normalized rows before importing.", url_for("perkfolio.preview", card_id=card.id,
                                                                       batch_id=batch.id))


@perkfolio_bp.route("/cards/<int:card_id>/import/<int:batch_id>", methods=["GET", "POST"])
def preview(card_id, batch_id):
    card = _card(card_id, write=request.method == "POST")
    batch = ImportBatch.query.filter_by(id=batch_id, card_id=card.id, uploaded_by=g.perkfolio_actor).first_or_404()
    if batch.state in {"confirmed", "duplicate"}:
        return redirect(_activity_url(card))
    if batch.state not in {"preview", imports.PREVIEW_STATE} or batch.created_at <= utcnow() - imports.PREVIEW_LIFETIME:
        return _show_import(card, error="This preview expired or was discarded. Upload the file again.", status=410)
    adapter = adapters_for(card.product)
    if not adapter:
        abort(404)
    if (batch.state != imports.PREVIEW_STATE or batch.mapping_version != adapter.mapping_version
            or not isinstance(batch.preview, dict)):
        return _show_import(card, error="This preview is no longer available. Upload the file again.", status=410)

    data = batch.preview
    candidates = imports.duplicate_candidates(card.id, data["rows"])
    if request.method == "POST":
        if _field("action") == "cancel":
            batch.state, batch.preview = "cancelled", None
            return _save("Preview discarded.", _activity_url(card))
        if _field("action") != "confirm":
            return _show_preview(card, batch, candidates, error="Choose Confirm import or Discard preview."), 400
        try:
            signature = _csv_preview_serializer(card.id, batch.id).loads(
                _field("preview_token"), max_age=int(imports.PREVIEW_LIFETIME.total_seconds()),
            )
            if signature != [_field("candidates"), fingerprint(data)]:
                raise InputError("Review the CSV preview again before importing.")
            if data["last_four"] != card.last_four or data["owner_id"] != card.owner_id:
                raise InputError("The selected card’s digits or owner changed. Upload the file again.")
            verification = adapter.card_verification(
                data["source_filename"], card.last_four, data["verification"] == "csv_card_column",
            )
            if verification != data["verification"]:
                raise InputError("The card verification changed. Upload the file again.")
            if verification == "selected_card_confirmation" and _field("confirm_selected_card") != "yes":
                raise InputError("Confirm that this single-card Chase export belongs to the selected card.")
            selected = {int(row) for row in request.form.getlist("rows")}
            changed_cycles = imports.confirm_import(card, batch, selected, _field("pre_open") == "yes",
                                                    _field("candidates"))
        except BadData:
            return _show_preview(card, batch, candidates, error="Review the CSV preview again before importing."), 400
        except InputError as error:
            return _show_preview(card, batch, candidates, error=str(error)), 400
        except ValueError:
            return _show_preview(card, batch, candidates, error="Select valid rows from this preview."), 400
        if changed_cycles:
            reconciliation.reconcile_matches(card, _tolerance())
            reconciliation.refresh_cycles(card, changed_cycles)
        message = f"Imported {batch.imported_count} rows." if changed_cycles else "This file was already imported."
        return _save(message, _activity_url(card))
    return _show_preview(card, batch, candidates)


def _csv_preview_serializer(card_id, batch_id):
    salt = f"perkfolio.csv:{g.perkfolio_actor}:{card_id}:{batch_id}"
    return URLSafeTimedSerializer(current_app.secret_key, salt=salt)


def _show_preview(card, batch, candidates, error=None):
    signature = imports.candidate_signature(candidates)
    data = batch.preview
    return render_template("perkfolio/preview.html", card=card, batch=batch, candidates=candidates, rows=data["rows"],
                           verification=data["verification"], candidate_signature=signature, error=error,
                           preview_token=_csv_preview_serializer(card.id, batch.id).dumps([signature, fingerprint(data)]),
                           counts=Counter(row["kind"] for row in data["rows"]))


def _reward_preview_serializer(card_id):
    return URLSafeTimedSerializer(current_app.secret_key, salt=f"perkfolio.chase-rewards:{g.perkfolio_actor}:{card_id}")


@perkfolio_bp.post("/cards/<int:card_id>/reconcile/preview")
def preview_rewards(card_id):
    card = _card(card_id)
    adapter = adapters_for(card.product)
    if not adapter:
        abort(404)
    try:
        clipboard = adapter.parse_rewards(request.form.get("rewards_text", ""))
        rows = clipboard.rows
        for row, location in zip(rows, clipboard.locations, strict=True):
            try:
                validate_reward_unit(card.product.program, row["unit"])
            except InputError as error:
                raise InputError(f"{location}. {error}") from None
    except InputError as error:
        return _show_reconcile(card, paste_error=str(error)), 400
    fields = [[str(row[key]) if row[key] is not None else "" for key in REWARD_PREVIEW_FIELDS] for row in rows]
    for row in rows:
        del row["unit"]
    proposed = reconciliation.preview_evidence(card, rows, _tolerance())
    return _show_rewards_preview(card, adapter, fields, proposed, representations=clipboard.representations)


def _reward_candidate_signature(proposed):
    def transaction_snapshot(transaction):
        return (transaction.id, str(transaction.transaction_date), str(transaction.post_date),
                str(transaction.original_amount), str(transaction.calculation.total),
                str(transaction.calculation.multiplier), redact_airline_ticket(transaction.description))

    return fingerprint([
        (duplicate, row["existing_id"], row["transition"], row["duplicate_warning"], row["allow_distinct"], row["occurrence_count"],
         decision.method if decision else None, decision.issue if decision else None,
         transaction_snapshot(decision.transaction) if decision and decision.transaction else None,
         [(transaction_snapshot(candidate.transaction), candidate.score, candidate.similarity)
          for candidate in decision.alternatives] if decision else [])
        for row, duplicate, decision in proposed
    ])


def _reward_destination(card):
    return [card.household_id, card.owner_id, card.last_four, reward_accounts.account_for_card(card).id]


def _show_rewards_preview(card, adapter, fields, proposed, *, representations, error=None, status=200):
    payload = {"fields": fields, "candidates": _reward_candidate_signature(proposed),
               "generation": household_reset.generation(card.household_id),
               "destination": _reward_destination(card), "representations": representations}
    return render_template(
        "perkfolio/rewards_preview.html", card=card, adapter=adapter,
        rows=proposed, preview_token=_reward_preview_serializer(card.id).dumps(payload),
        evidence_kinds=EVIDENCE_KINDS, representations=representations, error=error,
    ), status


def _load_rewards_preview(card, message):
    try:
        payload = _reward_preview_serializer(card.id).loads(_field("preview_token"), max_age=REWARD_PREVIEW_MAX_AGE)
    except BadData:
        raise InputError(message) from None
    if not isinstance(payload, dict) or not isinstance(payload.get("candidates"), str):
        raise InputError(message)
    fields = payload.get("fields")
    if not isinstance(fields, list) or not 1 <= len(fields) <= MAX_EVIDENCE_ROWS:
        raise InputError(message)
    rows = []
    for row in fields:
        if (not isinstance(row, list) or len(row) not in {7, len(REWARD_PREVIEW_FIELDS)}
                or not all(isinstance(value, str) for value in row) or row[-1] not in {"points", "miles"}):
            raise InputError(message)
        *values, unit = row
        validate_reward_unit(card.product.program, unit)
        status = values.pop() if len(values) == 7 else "unknown"
        rows.append(validate_reward_evidence(*values, require_amount=True, unit=unit, posting_status=status))
    if payload.get("generation", 0) != household_reset.generation(card.household_id):
        raise InputError("Activity was reset. Preview the issuer activity again.")
    if "destination" in payload and payload["destination"] != _reward_destination(card):
        raise InputError("The card or rewards account changed. Preview the issuer activity again.")
    representations = payload.get("representations", len(rows))
    if type(representations) is not int or not len(rows) <= representations <= 2 * len(rows):
        raise InputError(message)
    return fields, rows, payload["candidates"], representations


def _reward_match_choices(proposed):
    submitted = {name: request.form.getlist(name) for name in request.form if name.startswith("match_")}
    choices = {}
    selected_transactions = set()
    for index, (_, _, decision) in enumerate(proposed, 1):
        if not decision or not decision.alternatives:
            continue
        values = submitted.pop(f"match_{index}", [])
        if not values:
            raise InputError("Choose a transaction or Leave unmatched for review for every potential match.")
        candidates = {str(candidate.transaction.id): candidate.transaction for candidate in decision.alternatives}
        if len(values) != 1 or (values[0] != "unmatched" and values[0] not in candidates):
            raise InputError("Choose a transaction shown for this evidence entry.")
        transaction = candidates.get(values[0])
        if transaction:
            if transaction.id in selected_transactions:
                raise InputError("Choose each transaction for only one evidence entry.")
            selected_transactions.add(transaction.id)
        choices[index] = transaction
    if submitted:
        raise InputError("Choose a transaction shown for this evidence entry.")
    return choices


def _confirm_rewards(card):
    adapter = adapters_for(card.product)
    if not adapter:
        abort(404)
    try:
        fields, rows, signature, representations = _load_rewards_preview(
            card, f"Preview the {adapter.rewards_label} again before importing."
        )
    except InputError as error:
        return _show_reconcile(card, paste_error=str(error)), 400
    proposed = reconciliation.preview_evidence(card, rows, _tolerance())
    if signature != _reward_candidate_signature(proposed):
        return _show_rewards_preview(card, adapter, fields, proposed, representations=representations,
                                     error="Available matches changed. Review this new preview before importing.", status=409)
    try:
        choices = _reward_match_choices(proposed)
        allowed = {str(index) for index, (row, _, _) in enumerate(proposed, 1) if row["allow_distinct"]}
        requested = request.form.getlist("distinct")
        if set(requested) - allowed or len(set(requested)) != len(requested):
            raise InputError("Choose distinct occurrences from this preview.")
        distinct = {int(index) for index in requested}
    except InputError as error:
        return _show_rewards_preview(card, adapter, fields, proposed, representations=representations,
                                     error=str(error), status=400)

    added = reconciliation.add_evidence(card, g.perkfolio_actor, rows, source=adapter.rewards_source,
                                        distinct_indexes=distinct)
    new_indexes = [index for index, (_, duplicate, _) in enumerate(proposed, 1)
                   if not duplicate or index in distinct]
    imports_by_index = dict(zip(new_indexes, added, strict=True))
    deferred = set()
    for index, transaction in choices.items():
        entry = imports_by_index.get(index) or db.session.get(ObservedReward, proposed[index - 1][0]["existing_id"])
        if transaction is None:
            deferred.add(entry.id)
        else:
            reconciliation.manual_match(entry, transaction, g.perkfolio_actor, REWARD_PREVIEW_MATCH_REASON)
    changed = any(row["transition"] or row["duplicate_warning"] for row, _, _ in proposed)
    matches = reconciliation.reconcile_matches(card, _tolerance(), defer_ids=deferred) if added or changed else {}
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
                                                reconciliation.parse_evidence(request.form.get("evidence", ""), card.product.program.unit))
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
                raise InputError(f"The rounding tolerance must be between 0 and 10 {card.product.program.unit}.")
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
    return render_template("perkfolio/reconcile.html", card=card, evidence=evidence, adapter=adapters_for(card.product),
                           reviews=reconciliation.active_reviews(card.id), groups=reconciliation.repeated_reward_groups(evidence),
                           cycles=cycles, selected=selected, prefill=prefill,
                           statement_buckets=reconciliation.BUCKETS, evidence_kinds=EVIDENCE_KINDS,
                           statement_causes=reconciliation.REVIEW_CAUSES,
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
        elif action == "confirm_occurrence" and not transaction_evidence and not evidence.withdrawn_at:
            reward_accounts.account_for_card(card, lock=True)
            reconciliation.review_account_evidence(
                evidence, g.perkfolio_actor, confirm_occurrence=True, notes=_text("reason", "Reason", 255),
            )
        elif action == "clear" and transaction_evidence and not evidence.withdrawn_at:
            reconciliation.clear_manual_match(evidence)
        elif action == "match" and transaction_evidence and not evidence.withdrawn_at:
            txn_id = request.form.get("transaction_id", type=int) or request.form.get("candidate", type=int)
            transaction = CardTransaction.query.filter_by(card_id=card.id, id=txn_id).first_or_404()
            if evidence.match:
                raise InputError("Clear the existing match before selecting another transaction.")
            reconciliation.manual_match(evidence, transaction, g.perkfolio_actor,
                                        _text("reason", "Reason", 255, required=False) or "Selected during rewards review.")
        else:
            abort(400)
        reconciliation.reconcile_matches(card, _tolerance())
        return _save("Reward evidence updated.", url_for("perkfolio.reconcile", card_id=card.id))

    nearby = reconciliation.manual_candidates(evidence) if transaction_evidence and not evidence.withdrawn_at else []
    query = request.args.get("q", "").strip()[:255]
    results = []
    if transaction_evidence and not evidence.withdrawn_at and not evidence.match and (query or not nearby):
        candidates = CardTransaction.query.filter_by(card_id=card.id, kind=evidence.kind).options(
            joinedload(CardTransaction.calculation), joinedload(CardTransaction.match))
        if query:
            candidates = candidates.filter(db.or_(CardTransaction.description.contains(query, autoescape=True),
                db.cast(CardTransaction.transaction_date, db.String).contains(query, autoescape=True)))
        else:
            candidates = candidates.filter(CardTransaction.transaction_date == evidence.activity_date)
        results = candidates.filter(~CardTransaction.id.in_([c.transaction.id for c in nearby])).order_by(
            CardTransaction.transaction_date.desc(), CardTransaction.id).limit(50).all()
    return render_template("perkfolio/match.html", card=card, evidence=evidence, nearby=nearby,
                           transaction_evidence=transaction_evidence, results=results, query=query)


@perkfolio_bp.post("/cards/<int:card_id>/transactions/<int:transaction_id>/recalculate")
def recalculate_transaction(card_id, transaction_id):
    card = _card(card_id, write=True)
    transaction = CardTransaction.query.filter_by(id=transaction_id, card_id=card.id).first_or_404()
    if transaction.kind not in REWARD_TRANSACTION_KINDS:
        abort(404)
    recalculate(card, transaction, g.perkfolio_actor)
    reconciliation.reconcile_matches(card, _tolerance(), assign=False)
    reconciliation.refresh_cycles(card, {transaction.cycle_close})
    return _save("Transaction rewards recalculated.", _activity_url(card))
