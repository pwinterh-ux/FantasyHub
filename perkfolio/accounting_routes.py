"""Authenticated JSON entry points for the rewards accounting and rule review services."""
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal

from flask import abort, current_app, g, jsonify, request
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

from app import db
from services.csrf import csrf_token
from . import perkfolio_bp
from .models import (
    CardEarningRule, CardTransaction, EarningProposal, ObservedReward, RewardAccount, RewardActivityCoverage,
    RewardCalculationAudit,
)
from .routes import CSRF_KEY, _card, _household
from .services import discrepancies, reconciliation, reward_accounts, rule_review
from .validation import InputError, clean_text, decimal_input, iso_date, normalize_merchant

IMPACT_MAX_AGE = 15 * 60


def _data():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise InputError("Send a JSON object.")
    return body


def _string(data, key, default=""):
    value = data.get(key, default)
    if not isinstance(value, str):
        raise InputError(f"Provide text for {key.replace('_', ' ')}.")
    return value


def _date(data, key):
    return iso_date(_string(data, key), key.replace("_", " "))


def _id(data, key, *, required=True):
    value = data.get(key)
    if value is None and not required:
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 10:
        value = int(value)
    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise InputError(f"Choose a valid {key.replace('_', ' ')}.")
    return value


def _flag(data, key):
    value = data.get(key, False)
    if type(value) is not bool:
        raise InputError(f"Choose true or false for {key.replace('_', ' ')}.")
    return value


def _confirm(data):
    if not _flag(data, "confirm"):
        raise InputError("Explicit confirmation is required.")


def _commit(payload, *, status=200):
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify(error="The records changed while you were editing. Refresh and try again."), 409
    return jsonify(payload), status


def _snapshot(row):
    if row is None:
        return None
    fields = ("id", "household_id", "account_id", "program_id", "unit", "balance", "observed_on", "observed_at",
              "day_end", "scope", "source", "checkpoint", "notes", "supersedes_id", "created_by", "created_at")
    payload = {key: getattr(row, key) for key in fields}
    for key in ("observed_on", "observed_at", "created_at"):
        if payload[key] is not None:
            payload[key] = payload[key].isoformat() + ("Z" if key.endswith("_at") else "")
    return payload


def _proposal(row, *, details=False):
    payload = {key: getattr(row, key) for key in ("id", "card_id", "status", "revision", "terms")}
    payload["evidence"] = (row.evidence if details else {key: value for key, value in row.evidence.items()
                                                          if key not in {"support", "conflicts"}})
    if details:
        payload["decisions"] = [{key: getattr(item, key) for key in ("id", "actor_id", "action", "notes", "terms")}
                                | {"created_at": item.created_at.isoformat() + "Z"} for item in row.decisions]
        rule = CardEarningRule.query.filter_by(proposal_id=row.id).first()
        payload["rule_id"] = rule.id if rule else None
        payload["applied"] = bool(rule and rule.disabled_at is None)
    return payload


def _thresholds():
    return {"absolute": Decimal(str(current_app.config.get("PERKFOLIO_DISCREPANCY_ABSOLUTE", "0.02"))),
            "relative": Decimal(str(current_app.config.get("PERKFOLIO_DISCREPANCY_RELATIVE", "0.005")))}


def _json_dates(payload):
    """Flask defaults to HTTP date formatting. Accounting fields are ISO dates."""
    if isinstance(payload, (tuple, list)):
        return [_json_dates(item) for item in payload]
    if isinstance(payload, dict):
        return {key: _json_dates(value) for key, value in payload.items()}
    return payload.isoformat() if hasattr(payload, "isoformat") else payload


@perkfolio_bp.get("/api/session")
def accounting_session():
    return jsonify(csrf_token=csrf_token(CSRF_KEY))


@perkfolio_bp.route("/api/cards/<int:card_id>/balances", methods=["GET", "POST"])
def accounting_balances(card_id):
    card = _card(card_id, write=request.method == "POST")
    account = reward_accounts.account_for_card(card)
    if request.method == "GET":
        scope = request.args.get("scope")
        if scope and scope not in reward_accounts.SCOPES | {"unspecified"}:
            raise InputError("Choose a posted, available or legacy balance scope.")
        return jsonify(account_id=account.id, latest=_snapshot(reward_accounts.latest_balance(account, scope)),
                       history=[_snapshot(row) for row in reward_accounts.balance_history(account, scope=scope)])
    data = _data()
    stamp = _string(data, "observed_at")
    try:
        observed_at = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
    except ValueError:
        raise InputError("Enter an ISO observation time with its UTC offset.") from None
    prior = _id(data, "supersedes_id", required=False)
    checkpoint = _flag(data, "checkpoint")
    if checkpoint or prior:
        _confirm(data)
    supersedes = reward_accounts.balance_history(account).filter_by(id=prior).first_or_404() if prior else None
    row = reward_accounts.record_balance(
        account, decimal_input(_string(data, "balance"), "issuer balance"), _date(data, "observed_on"),
        _string(data, "scope"), g.perkfolio_actor, observed_at=observed_at, day_end=_flag(data, "day_end"),
        checkpoint=checkpoint, notes=_string(data, "notes"), supersedes=supersedes,
    )
    return _commit(_snapshot(row), status=201)


@perkfolio_bp.get("/api/cards/<int:card_id>/balance-validation")
def accounting_balance_validation(card_id):
    account = reward_accounts.account_for_card(_card(card_id))
    args = request.args
    balances = reward_accounts.balance_history(account)

    def get_balance(field):
        identifier = _id(args, field, required=False)
        return balances.filter_by(id=identifier).first_or_404() if identifier else None

    opening = get_balance("opening_id")
    if "through" in args:
        result = reward_accounts.estimate_balance(account, opening, _date(args, "through"))
    else:
        tolerance = decimal_input(_string(args, "tolerance", "0"), "balance tolerance")
        if tolerance < 0:
            raise InputError("Use a nonnegative balance tolerance.")
        result = reward_accounts.reconcile_balance(account, opening, get_balance("closing_id"), tolerance)
    return jsonify(_json_dates(asdict(result)))


@perkfolio_bp.get("/api/cards/<int:card_id>/movement")
def accounting_movement(card_id):
    account = reward_accounts.account_for_card(_card(card_id))
    args = request.args
    result = reward_accounts.account_movement(
        account, _date(args, "start"), _date(args, "end"), _string(args, "scope", "posted"),
    )
    return jsonify(_json_dates(asdict(result) | {"total": result.total}))


@perkfolio_bp.route("/api/cards/<int:card_id>/coverage", methods=["GET", "POST"])
def accounting_coverage(card_id):
    account = reward_accounts.account_for_card(_card(card_id, write=request.method == "POST"))
    coverages = RewardActivityCoverage.query.filter_by(account_id=account.id)
    if request.method == "GET":
        return jsonify(coverage=[{"id": row.id, "start": row.starts_on.isoformat(), "end": row.ends_on.isoformat(),
                                  "scope": row.scope, "revoked": row.revoked_at is not None}
                                 for row in coverages.order_by(RewardActivityCoverage.id)])
    data = _data()
    _confirm(data)
    if identifier := _id(data, "revoke_id", required=False):
        row = coverages.filter_by(id=identifier).first_or_404()
        reward_accounts.revoke_coverage(account, row, g.perkfolio_actor)
    else:
        row = reward_accounts.attest_coverage(account, _date(data, "start"), _date(data, "end"),
                                               _string(data, "scope"), g.perkfolio_actor)
    return _commit({"id": row.id})


@perkfolio_bp.post("/api/cards/<int:card_id>/share-account")
def accounting_share_account(card_id):
    card = _card(card_id, write=True)
    data = _data()
    _confirm(data)
    destination = _card(_id(data, "destination_card_id"))
    account = reward_accounts.account_for_card(destination)
    reward_accounts.share_account(card, account, g.perkfolio_actor)
    return _commit({"account_id": account.id})


@perkfolio_bp.get("/api/households/<int:household_id>/portfolio")
def accounting_portfolio(household_id):
    household = _household(household_id)
    args = request.args
    interval = (_date(args, "start"), _date(args, "end")) if "start" in args or "end" in args else None
    programs = reward_accounts.portfolio(household.id, _string(args, "scope", "posted"), interval=interval)
    for program in programs:
        for account in program["accounts"]:
            account["balance"] = _snapshot(account["balance"])
    return jsonify(programs=_json_dates(programs))


@perkfolio_bp.get("/api/households/<int:household_id>/transfer-candidates")
def accounting_transfer_candidates(household_id):
    household = _household(household_id)
    start, end = _date(request.args, "start"), _date(request.args, "end")
    if start > end:
        raise InputError("Choose a valid transfer date range.")
    return jsonify(candidates=[asdict(row) for row in reward_accounts.transfer_candidates(household.id, start, end)])


@perkfolio_bp.post("/api/households/<int:household_id>/transfer-candidates")
def accounting_confirm_transfer(household_id):
    household = _household(household_id)
    data = _data()
    _confirm(data)
    evidence = ObservedReward.query.join(RewardAccount, ObservedReward.reward_account_id == RewardAccount.id).filter(
        RewardAccount.household_id == household.id, ObservedReward.withdrawn_at.is_(None),
    )
    outgoing = evidence.filter(ObservedReward.id == _id(data, "outgoing_id")).first_or_404()
    incoming = evidence.filter(ObservedReward.id == _id(data, "incoming_id")).first_or_404()
    review = reward_accounts.confirm_transfer(household.id, outgoing, incoming, g.perkfolio_actor,
                                              _string(data, "notes"))
    return _commit({"id": review.id, "status": "confirmed"})


@perkfolio_bp.post("/api/cards/<int:card_id>/evidence/<int:evidence_id>/account-review")
def accounting_evidence_review(card_id, evidence_id):
    card = _card(card_id, write=True)
    account = reward_accounts.account_for_card(card, lock=True)
    row = ObservedReward.query.filter_by(id=evidence_id, card_id=card.id, reward_account_id=account.id,
                                        withdrawn_at=None).first_or_404()
    data = _data()
    _confirm(data)
    kind = _string(data, "kind") or None
    reconciliation.review_account_evidence(
        row, g.perkfolio_actor, kind=kind, confirm_occurrence=kind is None or _flag(data, "confirm_occurrence"),
        notes=_string(data, "notes"),
    )
    reconciliation.reconcile_matches(card, _thresholds()["absolute"], assign=False)
    return _commit({"id": row.id, "kind": row.kind, "duplicate_review": row.duplicate_review})


@perkfolio_bp.get("/api/cards/<int:card_id>/statement-validation")
def accounting_statement(card_id):
    card = _card(card_id)
    args = request.args
    if "closing_on" in args:
        validation = reconciliation.validate_statement(card, closing_on=_date(args, "closing_on"))
    else:
        validation = reconciliation.validate_statement(card, start=_date(args, "start"), end=_date(args, "end"))
    return jsonify(_json_dates(asdict(validation) | {
        "unmatched_evidence_count": len(validation.unmatched_evidence_ids),
    }))


@perkfolio_bp.get("/api/cards/<int:card_id>/discrepancies")
def accounting_discrepancies(card_id):
    card = _card(card_id)
    args = request.args
    start = _date(args, "start") if "start" in args else None
    end = _date(args, "end") if "end" in args else None
    if start and end and start > end:
        raise InputError("Choose a valid discrepancy range.")
    # Load original purchases as well as refunds inside the requested range.
    rows = discrepancies.analyze(card, discrepancies.matched_transactions(card, end=end), **_thresholds())
    return jsonify(transactions=[discrepancies.evidence_record(row) for row in rows
                                 if not start or row.transaction_date >= start])


@perkfolio_bp.route("/api/cards/<int:card_id>/proposals", methods=["GET", "POST"])
def accounting_proposals(card_id):
    card = _card(card_id, write=request.method == "POST")
    if request.method == "POST":
        proposals = discrepancies.refresh_proposals(card, g.perkfolio_actor, **_thresholds())
        return _commit({"proposals": [_proposal(row) for row in proposals]})
    return jsonify(proposals=[_proposal(row) for row in EarningProposal.query.filter_by(card_id=card.id)
                              .order_by(EarningProposal.id.desc())])


def _serializer(card, proposal):
    return URLSafeTimedSerializer(current_app.secret_key,
                                  salt=f"perkfolio.rule-impact:{g.perkfolio_actor}:{card.id}:{proposal.id}")


def _criteria(args):
    criteria = {key: _string(args, key) for key in ("category", "start", "end") if key in args}
    if "transaction_id" in args:
        criteria["transaction_id"] = _id(args, "transaction_id")
    if "merchant" in args:
        criteria["merchant"] = normalize_merchant(clean_text(_string(args, "merchant"), "Merchant", 255,
                                                              airline_ticket=True))
    return criteria


@perkfolio_bp.get("/api/cards/<int:card_id>/proposals/<int:proposal_id>/impact")
def accounting_impact(card_id, proposal_id):
    card = _card(card_id)
    proposal = rule_review.proposal_for_card(card, proposal_id).first_or_404()
    action = _string(request.args, "operation", "apply")
    criteria = _criteria(request.args)
    impact = rule_review.preview(card, proposal, action, criteria=criteria, **_thresholds())
    token = _serializer(card, proposal).dumps({"action": action, "criteria": criteria, "revision": proposal.revision,
                                               "signature": impact.signature})
    return jsonify(_json_dates(asdict(impact) | {"preview_token": token}))


@perkfolio_bp.route("/api/cards/<int:card_id>/proposals/<int:proposal_id>", methods=["GET", "POST"])
def accounting_proposal(card_id, proposal_id):
    card = _card(card_id, write=request.method == "POST")
    proposal = rule_review.proposal_for_card(card, proposal_id).first_or_404()
    if request.method == "GET":
        return jsonify(_proposal(proposal, details=True))
    data = _data()
    action = _string(data, "action")
    notes = _string(data, "notes")
    actor = g.perkfolio_actor
    if action in {"approve", "apply", "reverse", "recalculate"}:
        _confirm(data)
        try:
            signed = _serializer(card, proposal).loads(_string(data, "preview_token"), max_age=IMPACT_MAX_AGE)
        except BadData:
            raise rule_review.StaleImpact("Open a new impact preview before confirming.") from None
        if signed["action"] != ("apply" if action == "approve" else action):
            raise rule_review.StaleImpact("The preview is for a different operation.")
        if action == "approve":
            rule_review.approve(card, proposal, actor, signed["signature"], signed["revision"],
                                notes=notes, **_thresholds())
        else:
            count = rule_review.apply(card, proposal, actor, action, signed["signature"], signed["revision"],
                                      criteria=signed["criteria"], notes=notes, **_thresholds())
            return _commit({"id": proposal.id, "status": proposal.status, "recalculated": count})
    elif action == "edit":
        changes = data.get("terms")
        if not isinstance(changes, dict) or not all(value is None or isinstance(value, str)
                                                    for value in changes.values()):
            raise InputError("Provide the proposed rule terms as text fields.")
        rule_review.edit(proposal, changes, actor, notes)
    elif action == "return_to_review":
        rule_review.return_to_review(proposal, actor, notes)
    else:
        if action == "match_correction":
            _confirm(data)
            evidence = ObservedReward.query.filter_by(id=_id(data, "evidence_id"), card_id=card.id, withdrawn_at=None
                                                      ).first_or_404()
            transaction = CardTransaction.query.filter_by(id=_id(data, "transaction_id"), card_id=card.id
                                                         ).first_or_404()
            reconciliation.manual_match(evidence, transaction, actor,
                                        clean_text(notes, "Reviewer notes", 255, airline_ticket=True))
            reconciliation.reconcile_matches(card, _thresholds()["absolute"], assign=False)
        rule_review.record_decision(proposal, action, actor, notes)
    db.session.flush()
    return _commit(_proposal(proposal, details=True))


@perkfolio_bp.get("/api/cards/<int:card_id>/transactions/<int:transaction_id>/calculation-history")
def accounting_calculation_history(card_id, transaction_id):
    card = _card(card_id)
    transaction = CardTransaction.query.filter_by(card_id=card.id, id=transaction_id).first_or_404()
    rows = RewardCalculationAudit.query.filter_by(transaction_id=transaction.id).order_by(RewardCalculationAudit.id)
    return jsonify(calculations=[{key: getattr(row, key) for key in
                                  ("id", "proposal_id", "actor_id", "action", "before", "after")}
                                 | {"created_at": row.created_at.isoformat() + "Z"} for row in rows])
