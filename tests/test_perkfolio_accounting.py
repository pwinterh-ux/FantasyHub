"""Synthetic rewards accounting scenarios exercised through Perkfolio's normal entry points."""
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import inspect
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from app import db
from perkfolio.models import (
    CardEarningRule, CardTransaction, EarningProposal, EarningRule, HouseholdCard, ObservedReward,
    ProductVersion, ReviewItem, RewardBalance, RewardCalculationAudit, RewardMatch, TABLES,
)
from perkfolio.services import rule_review
from scripts.migrate_perkfolio import migrate
from test_perkfolio import (
    added_card, app, catalog_card, confirm_rewards, create_card, extra_activity, import_csv, ledger, login,
    preview_rewards, reward_preview_token, submit_evidence,
)

GAS = "gas_ev"
SAPPHIRE = "chase-sapphire-preferred"


def api(card, path):
    return f"/perkfolio/api/cards/{card}/{path}"


def post(browser, token, path, data):
    return browser.post(path, json=data, headers={"X-CSRF-Token": token})


def get(browser, path):
    response = browser.get(path)
    assert response.status_code == 200, response.data
    return response.json


def saved(browser, token, path, data, status=200):
    response = post(browser, token, path, data)
    assert response.status_code == status, response.data
    return response.json


def paste(browser, token, card, text, **choices):
    response = preview_rewards(browser, token, card, text)
    signature = reward_preview_token(response)
    result = confirm_rewards(browser, token, card, signature, **choices)
    assert result.status_code == 302, result.data
    return signature


def balance(browser, token, card, day, units, *, opening=False, scope="posted", day_end=True, **kwargs):
    request = dict(observed_on=day, balance=units, checkpoint=opening, day_end=day_end, scope=scope, **kwargs)
    return saved(browser, token, api(card, "balances"), request | {"confirm": True}, status=201)


PARTNER = "Transfer points to partners\nDec 5, 2026\nRedemption\n-24,000 pts\nShow more transaction details"
PARTNER_LARGE = "Transfer points to partners\nNov 30, 2026\nRedemption\n-257,000 pts\nShow more transaction details"
COMBINE = "Combine points\nDec 5, 2026\n143,223 pts\nShow more transaction details"


def test_chase_partner_activity_occurrences_and_pending_transition(app, ledger):
    browser, token, _, card = ledger
    text = f"Current & pending activity\n{PARTNER}\nPosted activity\n{PARTNER_LARGE}\n{COMBINE}"
    paste(browser, token, card, text)
    paste(browser, token, card, text)
    with app.app_context():
        rows = ObservedReward.query.order_by(ObservedReward.id).all()
        identities = {row.points: row.id for row in rows}
        assert [(row.kind, row.points, row.posting_status) for row in rows] == [
            ("partner_transfer", Decimal("-24000"), "pending"),
            ("partner_transfer", Decimal("-257000"), "posted"),
            ("transfer", Decimal("143223"), "posted"),
        ]
        assert RewardMatch.query.count() == 0
    text = f"Posted activity\n{PARTNER}\n{COMBINE}\n{COMBINE.replace('143,223', '-143,223')}\n{COMBINE}"
    page = preview_rewards(browser, token, card, text)
    assert b"Updates existing evidence to posted" in page.data
    assert b"Review occurrences" in page.data
    assert confirm_rewards(browser, token, card, reward_preview_token(page)).status_code == 302
    with app.app_context():
        assert ObservedReward.query.filter_by(id=identities[Decimal("-24000")]).one().posting_status == "posted"
        entries = ObservedReward.query.filter_by(kind="transfer", points=Decimal("143223")).all()
        assert {row.occurrence for row in entries} == {1, 2}
        assert {row.duplicate_review for row in entries} == {"required"}
        assert ObservedReward.query.count() == 5
    movement = get(browser, api(card, "movement?start=2026-11-29&end=2026-12-06"))
    assert movement["breakdown"] == {"partner_transfer": "-281000.00", "internal_out": "-143223.00"}
    assert "ambiguous_duplicate_activity" in movement["warnings"]


def test_distinct_identical_account_paste_requires_confirmation_and_cannot_replay(app, ledger):
    browser, token, _, card = ledger
    text = f"Posted activity\n{COMBINE}"
    paste(browser, token, card, text)
    page = preview_rewards(browser, token, card, text)
    assert b"as a separate issuer activity occurrence" in page.data
    signed = reward_preview_token(page)
    assert confirm_rewards(browser, token, card, signed, distinct="1").status_code == 302
    assert confirm_rewards(browser, token, card, signed, distinct="1").status_code == 409
    paste(browser, token, card, text)
    with app.app_context():
        assert ObservedReward.query.count() == 2
        assert {row.duplicate_review for row in ObservedReward.query} == {"confirmed"}


def test_balance_breakdown_coverage_boundary_and_supersession(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity(
        "1234,12/02/2026,12/02/2026,Matched Shop,Shopping,Sale,-10.00,",
        "1234,12/04/2026,12/04/2026,Estimate Shop,Shopping,Sale,-10.00,",
    ))
    submit_evidence(browser, token, card, """2026-12-02,Matched Shop,purchase,10.00,10,1,posted
2026-12-02,Unmatched Shop,purchase,20.00,20,1,posted
2026-12-02,Unmatched refund,refund,10.00,-10,1,posted
2026-12-03,Welcome bonus,welcome_bonus,,100,,posted
2026-12-03,Extra promotion,promotion_bonus,,5,,posted
2026-12-03,Combine points,transfer,,40,,posted
2026-12-03,Combine points,transfer,,-25,,posted
2026-12-03,Transfer points to partners,partner_transfer,,-60,,posted
2026-12-03,Other redemption,redemption,,-20,,posted
2026-12-03,Reward adjustment,adjustment,,-2,,posted
2026-12-03,Another reward,adjustment,,50,,pending
""")
    opening = balance(browser, token, card, "2026-12-01", "1000", opening=True)
    closing = balance(browser, token, card, "2026-12-06", "1058")
    path = api(card, "balance-validation")
    assert get(browser, path)["status"] == "missing_opening_balance"
    assert get(browser, f"{path}?opening_id={opening['id']}")["status"] == "missing_closing_balance"
    parameters = f"?opening_id={opening['id']}&closing_id={closing['id']}"
    assert get(browser, path + parameters)["status"] == "incomplete_activity_coverage"
    saved(browser, token, api(card, "coverage"), {
        "start": "2026-12-02", "end": "2026-12-06", "scope": "posted", "confirm": True,
    })
    result = get(browser, path + parameters)
    assert result["status"] == "reconciled" and result["variance"] == "0.00"
    assert result["calculated"] == "1058.00"
    assert result["movement"]["breakdown"] == {
        "purchase": "30.00", "refund": "-10.00", "welcome_bonus": "100.00", "promotion_bonus": "5.00",
        "internal_in": "40.00", "internal_out": "-25.00", "partner_transfer": "-60.00",
        "redemption": "-20.00", "adjustment": "-2.00",
    }
    assert sum(row["transaction_id"] is not None for row in result["movement"]["entries"]) == 1
    assert len(result["movement"]["pending_ids"]) == 1
    estimated = get(browser, f"{path}?opening_id={opening['id']}&through=2026-12-06")
    assert estimated["status"] == "estimated"
    assert estimated["issuer_closing"] is None
    # A nearby unmatched issuer row might be this sale, so expected points are held out.
    assert estimated["estimated_earnings"] == "0.00"
    corrected = balance(browser, token, card, "2026-12-03", "1059", day_end=False, supersedes_id=closing["id"])
    assert get(browser, f"{path}?opening_id={opening['id']}&closing_id={corrected['id']}")[
        "status"] == "ambiguous_activity_ordering"
    history = get(browser, api(card, "balances"))
    assert len(history["history"]) == 3 and history["latest"]["id"] == corrected["id"]
    assert history["history"][1]["id"] == corrected["id"]
    with app.app_context():
        assert ObservedReward.query.count() == 11


def test_available_scope_never_counts_the_same_pending_observation_twice(app, ledger):
    browser, token, _, card = ledger
    paste(browser, token, card, f"Current & pending activity\n{COMBINE}")
    opening = balance(browser, token, card, "2026-12-01", "0", scope="available", opening=True)
    closing = balance(browser, token, card, "2026-12-06", "143223", scope="available")
    saved(browser, token, api(card, "coverage"), {
        "start": "2026-12-02", "end": "2026-12-06", "scope": "available", "confirm": True,
    })
    url = api(card, f"balance-validation?opening_id={opening['id']}&closing_id={closing['id']}")
    assert get(browser, url)["status"] == "pending_activity_present"
    paste(browser, token, card, f"Posted activity\n{COMBINE}\nCurrent & pending activity\n{COMBINE}")
    assert get(browser, url)["status"] == "reconciled"
    with app.app_context():
        assert ObservedReward.query.count() == 1


def test_statement_comparisons_use_distinct_denominators_and_historical_close(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity(
        "1234,11/18/2026,11/18/2026,Matched Store,Shopping,Sale,-10.00,",
        "1234,11/19/2026,11/19/2026,Unmatched Store,Shopping,Sale,-20.00,",
    ))
    submit_evidence(browser, token, card, """2026-11-18,Matched Store,purchase,10,15,1.5,posted
2026-11-20,Different Store,purchase,25,25,1,posted
2026-11-20,Combine points,transfer,,200,,posted""")
    response = browser.post(f"/perkfolio/cards/{card}/reconcile", data={
        "csrf_token": token, "action": "statement", "closing": "2026-11-25", "total": "50", "cause": "unexplained",
    })
    assert response.status_code == 302
    with app.app_context():
        db.session.get(HouseholdCard, card).closing_day = 19
        db.session.commit()
    result = get(browser, api(card, "statement-validation?closing_on=2026-11-25"))
    assert result["expected"] == "30.00" and result["matched_expected"] == "10.00"
    assert result["matched_observed"] == "15.00" and result["unmatched_observed"] == "25.00"
    assert result["matched_variance"] == "5.00" and result["unaccounted_earnings"] == "10.00"
    assert result["issuer_earnings"] == "50.00" and result["account_activity"] == {"internal_in": "200.00"}
    assert result["matched_count"] == result["unmatched_count"] == len(result["unmatched_evidence_ids"]) == 1
    assert result["start"] == "2026-10-26" and result["end"] == "2026-11-25"


@pytest.fixture
def sapphire_history(app, ledger):
    browser, token, household, other_card = ledger
    card = added_card(catalog_card(app, browser, token, household, SAPPHIRE, "2222"))
    # Model a synthetic historical rule version with no gas bonus. The real
    # staging catalog already awards 3x to correctly classified gas activity.
    with app.app_context():
        EarningRule.query.filter_by(code="gas-ev").delete()
        db.session.commit()
    rows = [
        ("09/12/2026", "Oak Fuel", "Gas", "30.00"),
        ("10/05/2026", "River Fuel", "Gas", "30.00"),
        ("11/02/2026", "Hill Fuel", "Gas", "30.00"),
        ("10/12/2026", "Field Fuel", "Gas", "10.00"),
        ("09/05/2026", "Lyft Ride A", "Travel", "10.00"),
        ("09/15/2026", "Lyft Ride B", "Travel", "10.00"),
        ("09/20/2026", "Cafe One", "Food & Drink", "10.00"),
        ("10/20/2026", "Test Streams", "Streaming", "10.00"),
        ("10/21/2026", "Test Hotel", "Travel", "10.00"),
        ("11/12/2026", "Test Shop", "Shopping", "10.00"),
    ]
    import_csv(browser, token, card, extra_activity(*(
        f"2222,{day},{day},{merchant},{category},Sale,-{amount}," for day, merchant, category, amount in rows
    )))
    import_csv(browser, token, other_card, extra_activity(
        "1234,09/12/2026,09/12/2026,Oak Fuel,Gas,Sale,-30.00,"))
    observed = [90, 90, 90, 10, 50, 50, 30, 30, 20, Decimal("10.01")]
    submit_evidence(browser, token, card, "\n".join(
        f"{date(2026, int(day[:2]), int(day[3:5]))},{merchant},purchase,{amount},{actual},,posted"
        for (day, merchant, _, amount), actual in zip(rows, observed, strict=True)
    ))
    return browser, token, card, other_card


def proposals(browser, token, card):
    return saved(browser, token, api(card, "proposals"), {})["proposals"]


def rule_proposal(app, card, scope, selector, *, start="2026-05-01", end="2026-07-31"):
    with app.app_context():
        proposal = EarningProposal(card_id=card, issue_key=f"{scope}:{selector}", evidence={}, terms={
            "scope": scope, "selector": selector, "mode": "total", "multiplier": "4",
            "effective_from": start, "effective_through": end, "category": None,
        })
        db.session.add(proposal)
        db.session.commit()
        return proposal.id


def rule_operation(browser, token, path, action, status=200):
    impact = get(browser, path + "/impact")
    return saved(browser, token, path, {"action": action, "confirm": True, "preview_token": impact["preview_token"]},
                 status=status)


@pytest.mark.parametrize(("installed", "proposed"), [
    (("category", "travel"), ("merchant", "UNITED AIRLINES")),
    (("promotion", "UNITED"), ("category", "travel")),
])
def test_ink_preferred_blocks_overlapping_travel_and_united_rules(app, ledger, installed, proposed):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity("1234,06/10/2026,06/10/2026,United Airlines,Travel,Sale,-10.00,"))
    first = api(card, f"proposals/{rule_proposal(app, card, *installed)}")
    rule_operation(browser, token, first, "approve")
    assert rule_operation(browser, token, first, "apply")["recalculated"] == 1

    second = api(card, f"proposals/{rule_proposal(app, card, *proposed)}")
    impact = get(browser, second + "/impact")
    assert [item["kind"] for item in impact["conflicts"]] == ["approved_rule_overlap"]
    rule_operation(browser, token, second, "approve", status=400)
    assert get(browser, second)["status"] == "open"

    import_csv(browser, token, card, extra_activity("1234,06/11/2026,06/11/2026,United Airlines,Hotels,Sale,-20.00,"))
    with app.app_context():
        assert CardEarningRule.query.filter_by(card_id=card).count() == 1
        rows = CardTransaction.query.filter_by(card_id=card).order_by(CardTransaction.transaction_date).all()
        assert [(row.calculation.category, row.calculation.total) for row in rows] == [("Travel", 40), ("Travel", 80)]


def test_overlap_follows_effective_product_versions_without_imported_rows(app, ledger):
    browser, token, household, _ = ledger
    card = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567"))
    with app.app_context():
        product_id = db.session.get(HouseholdCard, card).product_id
        db.session.add(ProductVersion(product_id=product_id, label="Temporary catalog without United mapping",
                                      effective_from=date(2026, 6, 1), effective_through=date(2026, 6, 30)))
        db.session.commit()
    merchant = api(card, f"proposals/{rule_proposal(app, card, 'merchant', 'UNITED AIRLINES')}")
    rule_operation(browser, token, merchant, "approve")
    rule_operation(browser, token, merchant, "apply")
    travel = api(card, f"proposals/{rule_proposal(app, card, 'category', 'travel')}")

    for day, overlaps in [("2026-05-31", False), ("2026-06-01", True), ("2026-06-30", True), ("2026-07-01", False)]:
        saved(browser, token, travel, {"action": "edit", "terms": {"effective_from": day, "effective_through": day}})
        impact = get(browser, travel + "/impact")
        assert not impact["transactions"]
        assert bool(impact["conflicts"]) == overlaps

    rule_operation(browser, token, travel, "approve")
    rule_operation(browser, token, travel, "apply")
    import_csv(browser, token, card, extra_activity(
        "4567,07/01/2026,07/01/2026,United Airlines,Travel,Sale,-10.00,",
        "4567,07/01/2026,07/01/2026,Other Airline,Travel,Sale,-20.00,",
    ))
    with app.app_context():
        rows = CardTransaction.query.filter_by(card_id=card).order_by(CardTransaction.id).all()
        assert [(row.calculation.category, row.calculation.total) for row in rows] == [
            ("United purchases", 40), ("Travel", 80),
        ]


@pytest.mark.parametrize("override_first", [True, False])
def test_ink_preferred_blocks_manual_override_overlap_in_both_directions(app, ledger, override_first):
    browser, token, _, card = ledger
    travel = api(card, f"proposals/{rule_proposal(app, card, 'category', 'travel')}")
    if not override_first:
        rule_operation(browser, token, travel, "approve")
        rule_operation(browser, token, travel, "apply")
    response = browser.post(f"/perkfolio/cards/{card}/rules", data={
        "csrf_token": token, "merchant": "United Airlines", "category": "travel", "rate": "5",
        "effective_from": "2026-06-01",
    })
    assert response.status_code == (302 if override_first else 400)
    if override_first:
        assert [item["kind"] for item in get(browser, travel + "/impact")["conflicts"]] == ["merchant_override_overlap"]
        rule_operation(browser, token, travel, "approve", status=400)


def test_import_preserves_transaction_and_flags_preexisting_rule_overlap(app, ledger):
    browser, token, _, card = ledger
    proposal_ids = [rule_proposal(app, card, "category", "travel"),
                    rule_proposal(app, card, "merchant", "UNITED AIRLINES")]
    with app.app_context():
        for proposal_id in proposal_ids:
            proposal = db.session.get(EarningProposal, proposal_id)
            proposal.status = "approved"
            db.session.add(rule_review._make_rule(proposal, proposal.terms))
        db.session.commit()

    import_csv(browser, token, card, extra_activity("1234,06/10/2026,06/10/2026,United Airlines,Travel,Sale,-10.00,"))
    submit_evidence(browser, token, card, "2026-06-10,United Airlines,purchase,10.00,40,4,posted")
    with app.app_context():
        row = CardTransaction.query.filter_by(card_id=card).one()
        assert row.calculation.confidence == "needs_review" and row.calculation.total == 0
        assert row.calculation.classification_source == "card_rule_conflict" and not row.calculation.components
        assert row.match.evidence.points == 40
        review = ReviewItem.query.filter_by(card_id=card, reference=f"match:rule:{row.id}").one()
        assert "Overlapping card rules" in review.detail


def test_sapphire_discovery_proposals_conflicts_and_provenance(app, sapphire_history):
    browser, token, card, other_card = sapphire_history
    found = proposals(browser, token, card)
    assert {(row["terms"]["scope"], row["terms"]["selector"]) for row in found} == {
        ("category", GAS), ("promotion", "LYFT"),
    }
    assert [row["revision"] for row in proposals(browser, token, card)] == [1, 1]
    gas = next(row for row in found if row["terms"]["scope"] == "category")
    lyft = next(row for row in found if row["terms"]["scope"] == "promotion")
    assert gas["evidence"]["existing_rate"] == "1.0000" and gas["evidence"]["suggested_total_rate"] == "3.0000"
    assert gas["evidence"]["distinct_merchants"] == 3
    detail = get(browser, api(card, f"proposals/{gas['id']}"))
    assert detail["evidence"]["evidence_strength"] == "limited"
    assert detail["evidence"]["conflicts"][0]["merchant"] == "FIELD FUEL"
    assert lyft["terms"]["mode"] == "bonus" and lyft["terms"]["multiplier"] == "3.0000"
    assert lyft["terms"]["effective_from"] is None and lyft["evidence"]["observed_from"] == "2026-09-05"
    analysis = get(browser, api(card, "discrepancies"))["transactions"]
    assert {row["merchant"] for row in analysis if not row["material"]} == {
        "CAFE ONE", "TEST STREAMS", "TEST HOTEL", "TEST SHOP", "FIELD FUEL",
    }
    assert not proposals(browser, token, other_card)


def test_approve_apply_reverse_and_audit_without_changing_matches(app, sapphire_history):
    browser, token, card, other_card = sapphire_history
    items = proposals(browser, token, card)
    gas = next(row for row in items if row["terms"]["scope"] == "category")
    lyft = next(row for row in items if row["terms"]["scope"] == "promotion")
    path = api(card, f"proposals/{gas['id']}")
    assert browser.get(path + "/impact").status_code == 400
    saved(browser, token, path, {"action": "edit", "terms": {
        "effective_from": "2026-09-01", "effective_through": "2026-11-30",
    }})
    review = get(browser, path + "/impact")
    assert review["expected_before"] == "100.00" and review["expected_after"] == "300.00"
    assert (review["resolved"], review["introduced"]) == (3, 1)
    with app.app_context():
        assert CardEarningRule.query.count() == RewardCalculationAudit.query.count() == 0
        evidence = {row.id: row.points for row in ObservedReward.query}
        matches = {row.id: (row.transaction_id, row.evidence_id) for row in RewardMatch.query}
    decision = {"action": "approve", "confirm": True, "preview_token": review["preview_token"]}
    assert post(browser, "", path, decision).status_code == 403
    stranger, stranger_token = login(app, 2)
    assert post(stranger, stranger_token, path, decision).status_code == 404
    assert saved(browser, token, path, decision)["status"] == "approved"
    assert post(browser, token, path, decision | {"action": "apply"}).status_code == 409
    with app.app_context():
        assert CardEarningRule.query.count() == 0
    fresh = get(browser, path + "/impact")
    apply = {"action": "apply", "confirm": True, "preview_token": fresh["preview_token"]}
    assert saved(browser, token, path, apply)["recalculated"] == 4
    assert saved(browser, token, path, apply)["recalculated"] == 0
    with app.app_context():
        assert {row.id: row.points for row in ObservedReward.query} == evidence
        assert {row.id: (row.transaction_id, row.evidence_id) for row in RewardMatch.query} == matches
        assert CardTransaction.query.filter_by(card_id=other_card).one().calculation.total == 30
    transaction_id = review["transactions"][0]["transaction_id"]
    history = get(browser, api(card, f"transactions/{transaction_id}/calculation-history"))["calculations"]
    assert [history[0][key]["total"] for key in ("before", "after")] == ["30.00", "90.00"]
    review = get(browser, path + f"/impact?operation=recalculate&transaction_id={transaction_id}")
    assert len(review["transactions"]) == 1
    assert saved(browser, token, path, {"action": "recalculate", "confirm": True,
                                       "preview_token": review["preview_token"]})["recalculated"] == 0
    lyft_path = api(card, f"proposals/{lyft['id']}")
    saved(browser, token, lyft_path, {"action": "edit", "terms": {
        "effective_from": "2026-09-01", "effective_through": "2026-12-31",
    }})
    conflict = get(browser, lyft_path + "/impact")
    assert conflict["conflicts"][0]["kind"] == "catalog_promotion_overlap"
    assert post(browser, token, lyft_path, {"action": "approve", "confirm": True,
                                           "preview_token": conflict["preview_token"]}).status_code == 400
    assert saved(browser, token, lyft_path, {"action": "reject", "notes": "Use a narrower time window."})[
        "status"] == "rejected"
    reversal = get(browser, path + "/impact?operation=reverse")
    assert saved(browser, token, path, {"action": "reverse", "confirm": True,
                                       "preview_token": reversal["preview_token"]})["recalculated"] == 4
    with app.app_context():
        assert {row.id: row.points for row in ObservedReward.query} == evidence
        assert {row.id: (row.transaction_id, row.evidence_id) for row in RewardMatch.query} == matches
        assert RewardCalculationAudit.query.count() == 8
        assert db.session.get(EarningProposal, gas["id"]).status == "superseded"


def test_stale_impact_and_partial_failure_rollback(app, sapphire_history, monkeypatch):
    browser, token, card, _ = sapphire_history
    gas = next(row for row in proposals(browser, token, card) if row["terms"]["scope"] == "category")
    path = api(card, f"proposals/{gas['id']}")
    saved(browser, token, path, {"action": "edit", "terms": {
        "effective_from": "2026-09-01", "effective_through": "2026-11-30",
    }})
    stale = get(browser, path + "/impact")
    import_csv(browser, token, card, extra_activity(
        "2222,11/14/2026,11/14/2026,Lake Fuel,Gas,Sale,-5.00,",
    ))
    assert post(browser, token, path, {"action": "approve", "confirm": True,
                                      "preview_token": stale["preview_token"]}).status_code == 409
    fresh = get(browser, path + "/impact")
    saved(browser, token, path, {"action": "approve", "confirm": True, "preview_token": fresh["preview_token"]})
    fresh = get(browser, path + "/impact")
    calculate = rule_review.recalculate
    calls = []

    def fail_partway(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("synthetic recalculation failure")
        return calculate(*args, **kwargs)

    monkeypatch.setattr(rule_review, "recalculate", fail_partway)
    request = {"action": "apply", "confirm": True, "preview_token": fresh["preview_token"]}
    with pytest.raises(RuntimeError, match="synthetic recalculation failure"):
        post(browser, token, path, request)
    with app.app_context():
        assert CardEarningRule.query.count() == RewardCalculationAudit.query.count() == 0
        txn = CardTransaction.query.filter_by(card_id=card, description="Oak Fuel").one()
        assert txn.calculation.total == 30 and txn.match.evidence.points == 90
    assert get(browser, path)["status"] == "approved"


def test_household_shared_accounts_transfer_candidates_and_currency_isolation(app, ledger):
    browser, token, household, first = ledger
    feeding = added_card(catalog_card(app, browser, token, household, SAPPHIRE, "2222"))
    destination = added_card(catalog_card(app, browser, token, household, SAPPHIRE, "3333"))
    miles = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567"))
    assert post(browser, token, api(feeding, "share-account"), {
        "destination_card_id": miles, "confirm": True,
    }).status_code == 400
    saved(browser, token, api(feeding, "share-account"), {"destination_card_id": first, "confirm": True})
    saved_balance = balance(browser, token, first, "2026-12-06", "100")
    assert get(browser, api(feeding, "balances"))["latest"]["id"] == saved_balance["id"]
    balance(browser, token, destination, "2026-12-06", "500")
    balance(browser, token, miles, "2026-12-06", "720")
    paste(browser, token, feeding, f"Posted activity\n{COMBINE.replace('143,223', '-100')}\n{PARTNER}")
    paste(browser, token, destination, f"Posted activity\n{COMBINE.replace('143,223', '100')}")
    paste(browser, token, miles, f"Posted activity\n{COMBINE.replace('143,223 pts', '100 miles')}")
    portfolio_path = f"/perkfolio/api/households/{household}/portfolio"
    portfolio = {row["unit"]: row for row in get(browser, portfolio_path)["programs"]}
    assert (portfolio["points"]["observed_total"], portfolio["miles"]["observed_total"]) == ("600.00", "720.00")
    assert len(portfolio["points"]["accounts"]) == 2
    candidates = get(browser, f"/perkfolio/api/households/{household}/transfer-candidates"
                              "?start=2026-12-01&end=2026-12-06")["candidates"]
    assert len(candidates) == 1 and candidates[0]["status"] == "unconfirmed"
    confirmed_path = f"/perkfolio/api/households/{household}/transfer-candidates"
    confirmation = {key: candidates[0][key] for key in ("outgoing_id", "incoming_id")}
    confirmation.update(confirm=True, notes="Both issuer activity entries were verified.")
    paired = saved(browser, token, confirmed_path, confirmation)
    assert saved(browser, token, confirmed_path, confirmation) == paired
    assert get(browser, confirmed_path + "?start=2026-12-01&end=2026-12-06")["candidates"][0][
        "status"] == "confirmed"
    portfolio = get(browser, portfolio_path + "?start=2026-12-01&end=2026-12-06")["programs"]
    assert all(row["observed_net_purchase_rewards"] == "0.00" for row in portfolio)
    movement = get(browser, api(first, "movement?start=2026-12-01&end=2026-12-06"))
    assert movement["breakdown"] == {"internal_out": "-100.00", "partner_transfer": "-24000.00"}
    stranger, stranger_token = login(app, 2)
    _, other = create_card(app, stranger, stranger_token, owner=2)
    assert stranger.get(portfolio_path).status_code == 404
    assert post(stranger, stranger_token, confirmed_path, confirmation).status_code == 404
    assert browser.get(api(other, "balances")).status_code == 404
    assert post(browser, token, api(destination, "share-account"), {
        "destination_card_id": other, "confirm": True,
    }).status_code == 404


def test_additive_migration_backfills_balance_and_compiles_mysql(app, ledger):
    _, _, _, card = ledger
    with app.app_context():
        account = db.session.get(HouseholdCard, card).reward_account
        account.balance, account.balance_as_of = Decimal("1500"), date(2026, 11, 6)
        db.session.commit()
        with db.engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE perkfolio_observed_rewards DROP COLUMN posting_status")
            connection.exec_driver_sql("ALTER TABLE perkfolio_observed_rewards DROP COLUMN duplicate_review")
        migrate()
        migrate()
        columns = {row["name"] for row in inspect(db.engine).get_columns("perkfolio_observed_rewards")}
        assert {"posting_status", "duplicate_review"} <= columns
        record = RewardBalance.query.one()
        assert record.balance == 1500 and record.scope == "unspecified"
        assert not record.checkpoint and record.source == "legacy_saved"
        for table in TABLES:
            assert str(CreateTable(table).compile(dialect=mysql.dialect()))


def test_estimate_includes_unmatched_expected_rewards_without_creating_activity(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity(
        "1234,12/08/2026,12/08/2026,Unmatched Sale,Shopping,Sale,-10.00,",
    ))
    opening = balance(browser, token, card, "2026-12-01", "10", opening=True)
    path = api(card, f"balance-validation?opening_id={opening['id']}")
    estimate = get(browser, path + "&through=2026-12-10")
    assert estimate["status"] == "estimated" and estimate["calculated"] == "20.00"
    assert estimate["estimated_earnings"] == "10.00" and len(estimate["estimated_transactions"]) == 1
    closing = balance(browser, token, card, "2026-12-10", "10.01")
    saved(browser, token, api(card, "coverage"), {
        "start": "2026-12-02", "end": "2026-12-10", "scope": "posted", "confirm": True,
    })
    actual = get(browser, path + f"&closing_id={closing['id']}&tolerance=0.01")
    assert actual["status"] == "within_tolerance" and actual["calculated"] == "10.00"
    with app.app_context():
        assert ObservedReward.query.count() == 0


def test_card_specific_lyft_bonus_adds_only_the_previewed_component(app, sapphire_history):
    browser, token, card, _ = sapphire_history
    lyft = next(row for row in proposals(browser, token, card) if row["terms"]["scope"] == "promotion")
    path = api(card, f"proposals/{lyft['id']}")
    saved(browser, token, path, {"action": "edit", "terms": {
        "effective_from": "2026-09-01", "effective_through": "2026-09-30",
    }})
    before = get(browser, path + "/impact")
    assert before["resolved"] == 2 and not before["conflicts"]
    assert [row["multiplier"] for row in before["transactions"][0]["after"]["components"]] == [
        "1.0000", "1.0000", "3.0000",
    ]
    saved(browser, token, path, {"action": "approve", "confirm": True, "preview_token": before["preview_token"]})
    fresh = get(browser, path + "/impact")
    saved(browser, token, path, {"action": "apply", "confirm": True, "preview_token": fresh["preview_token"]})
    with app.app_context():
        assert {txn.calculation.total for txn in CardTransaction.query.filter(
            CardTransaction.card_id == card, CardTransaction.merchant.startswith("LYFT"))} == {50}


def test_rewards_preview_stays_bound_to_the_selected_issuer_account(app, ledger):
    browser, token, household, destination = ledger
    card = added_card(catalog_card(app, browser, token, household, SAPPHIRE, "2222"))
    page = preview_rewards(browser, token, card, f"Posted activity\n{COMBINE}")
    signed = reward_preview_token(page)
    saved(browser, token, api(card, "share-account"), {"destination_card_id": destination, "confirm": True})
    rejection = confirm_rewards(browser, token, card, signed)
    assert rejection.status_code == 400 and b"The card or rewards account changed" in rejection.data
    with app.app_context():
        assert ObservedReward.query.count() == 0
