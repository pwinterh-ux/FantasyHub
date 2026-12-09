from collections import Counter
import csv
from datetime import date
from decimal import Decimal
from hashlib import sha256
from html import unescape
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from types import ModuleType
from urllib.parse import parse_qs, urlsplit

import pytest
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import event, inspect, text
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from app import create_app, db
from models import User
from perkfolio.catalog import INK_PREFERRED, PRODUCTS
from perkfolio.importers.registry import adapters_for
from perkfolio.importers.chase import MAX_BYTES, MAX_ROWS, parse_activity, parse_filename
from perkfolio.importers.chase_rewards import parse_rewards_text
from perkfolio.models import (
    CardProduct, CardRuleOverride, CardTransaction, EarningRule, Household, HouseholdCard, HouseholdMember, ImportBatch, ObservedReward,
    ProductVersion, ReconciliationCycle, ReviewItem, RewardCalculation, RewardComponent, RewardMatch, RewardProgram, TABLES,
)
from perkfolio.services import reconciliation
from perkfolio.services.reward_engine import calculate
from perkfolio.validation import MAX_EVIDENCE_ROWS, MAX_EVIDENCE_TEXT, InputError, clean_text, fingerprint, normalize_merchant
from scripts.migrate_perkfolio import downgrade, migrate

FIXTURES = Path(__file__).with_name("fixtures") / "perkfolio"
ACTIVITY = (FIXTURES / "chase_activity.csv").read_bytes()
SINGLE_CARD = (FIXTURES / "chase_single_card_activity.csv").read_bytes()
EVIDENCE = (FIXTURES / "issuer_evidence.csv").read_text()
CHASE_REWARDS = (FIXTURES / "chase_rewards.txt").read_text()
REWARD_TRANSACTIONS = (FIXTURES / "chase_rewards_transactions.csv").read_bytes()
UNITED_REWARDS = (FIXTURES / "united_rewards.txt").read_text()
UNITED_TRANSACTIONS = (FIXTURES / "united_rewards_transactions.csv").read_bytes()
CHASE_HEADER = ACTIVITY.splitlines(keepends=True)[0].decode()


@pytest.fixture
def app(monkeypatch, tmp_path):
    config = ModuleType("config")
    config.TESTING = True
    config.SECRET_KEY = "perkfolio-test-session"
    config.PERKFOLIO_ENABLED = True
    config.SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'perkfolio.sqlite'}"
    monkeypatch.setitem(sys.modules, "config", config)
    application = create_app()
    with application.app_context():
        @event.listens_for(db.engine, "connect")
        def foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")
        db.engine.dispose()
        db.metadata.create_all(bind=db.engine, tables=[table for table in db.metadata.sorted_tables if table not in TABLES])
        migrate()
        db.session.add_all([
            User(id=1, username="card-owner", email="owner@example.test"),
            User(id=2, username="other-owner", email="other@example.test"),
            User(id=3, username="household-partner", email="partner@example.test"),
        ])
        db.session.commit()
    return application


def login(app, user=1):
    client = app.test_client()
    with client.session_transaction() as state:
        state["_user_id"], state["_fresh"] = str(user), True
    page = client.get("/perkfolio")
    assert page.status_code == 200
    with client.session_transaction() as state:
        return client, state["perkfolio_csrf"]


def create_card(app, browser, token, owner=1, last_four="1234", opened="2020-01-01", closing=25):
    created = browser.post("/perkfolio/households", data={"csrf_token": token, "name": f"Household {owner}",
                                                         "member": f"Owner {owner}"})
    assert created.status_code == 302
    with app.app_context():
        household = Household.query.filter_by(name=f"Household {owner}").one()
        member = HouseholdMember.query.filter_by(household_id=household.id).one()
        product = CardProduct.query.filter_by(code=INK_PREFERRED).one()
        identifiers = household.id, member.id, product.id
    household_id, member_id, product_id = identifiers
    path = f"/perkfolio/households/{household_id}/cards/new"
    assert b"Advanced dates" in browser.get(path).data
    created = browser.post(path, data=dict(csrf_token=token, product=product_id, owner=member_id, last_four=last_four,
                                           opened_on=opened, closing_day=closing, due_day=21, accept_rules="yes"))
    assert created.status_code == 302, created.get_data(as_text=True)
    with app.app_context():
        card_id = HouseholdCard.query.filter_by(household_id=household_id).one().id
    return household_id, card_id


@pytest.fixture
def ledger(app):
    client, token = login(app)
    household, card = create_card(app, client, token)
    return client, token, household, card


def preview(browser, token, card, csv_bytes=ACTIVITY, filename="activity.csv"):
    return browser.post(f"/perkfolio/cards/{card}/import", data={
        "csrf_token": token, "activity": (BytesIO(csv_bytes), filename),
    })


def confirm(browser, token, path, *, enabled=False, rows=None, confirm_card=False):
    page = browser.get(path)
    assert page.status_code == 200
    markup = page.get_data(as_text=True)
    signature = re.search(r'name="candidates" value="([a-f0-9]+)"', markup)[1]
    if rows is None:
        rows = re.findall(r'name="rows" value="([0-9]+)"[^>]* checked', markup)
    return browser.post(path, data=dict(csrf_token=token, action="confirm", rows=rows, candidates=signature,
                                        preview_token=reward_preview_token(page),
                                        pre_open="yes" if enabled else "",
                                        confirm_selected_card="yes" if confirm_card else ""))


def import_csv(browser, token, card, raw=ACTIVITY):
    response = preview(browser, token, card, raw)
    assert response.status_code == 302, response.get_data(as_text=True)
    assert "/import/" in response.location
    checked = confirm(browser, token, response.location)
    assert checked.status_code == 302, checked.get_data(as_text=True)
    return response.location


def submit_evidence(browser, token, card, evidence=EVIDENCE):
    response = browser.post(f"/perkfolio/cards/{card}/reconcile", data={
        "csrf_token": token, "action": "evidence", "evidence": evidence,
    })
    assert response.status_code == 302, response.get_data(as_text=True)


def preview_rewards(browser, token, card, rewards=CHASE_REWARDS):
    return browser.post(f"/perkfolio/cards/{card}/reconcile/preview",
                        data={"csrf_token": token, "rewards_text": rewards})


def reward_preview_token(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    return re.search(r'name="preview_token" value="([^"]+)"', response.get_data(as_text=True))[1]


def confirm_rewards(browser, token, card, preview_token, *, follow_redirects=False, **choices):
    return browser.post(f"/perkfolio/cards/{card}/reconcile", follow_redirects=follow_redirects,
                        data=dict(csrf_token=token, action="confirm_rewards", preview_token=preview_token, **choices))


def extra_activity(*rows):
    return (CHASE_HEADER + "\n".join(rows) + "\n").encode()


def statement(browser, token, card, *, closing="2026-11-25", **fields):
    payload = dict(csrf_token=token, action="statement", closing=closing, cause="unexplained", **fields)
    return browser.post(f"/perkfolio/cards/{card}/reconcile", data=payload)


def test_chase_parser_types_amounts_and_merchant_punctuation():
    file_hash, rows, verification = parse_activity(ACTIVITY, "1234")
    assert verification == "csv_card_column"
    assert file_hash == sha256(ACTIVITY).hexdigest()
    assert len(rows) == 33
    assert Counter(row["kind"] for row in rows) == {"purchase": 20, "payment": 9, "refund": 3, "fee": 1}
    assert rows[0]["original_amount"] == "-45.63" and rows[0]["eligible_spend"] == "45.63"
    assert rows[0]["description"] == "COMCAST   / XFINITY TEST"
    assert {row["merchant"] for row in rows[:3]} == {"COMCAST XFINITY TEST"}
    for row, observed in zip(rows[:7], reconciliation.parse_evidence(EVIDENCE)[:7], strict=True):
        assert row["merchant"] == observed["merchant"]
    assert normalize_merchant("Lyft— * Park__112") == "LYFT PARK 112"
    assert all(Decimal(row["eligible_spend"]) == 0 for row in rows if row["kind"] == "payment")
    assert not any("memo" in key.lower() for key in rows[0])


@pytest.mark.parametrize("description,masked", [
    ("UNITED 0167429900240", "UNITED TICKET XXXXXXXXX0240"),
    ("united0167429900240", "UNITED TICKET XXXXXXXXX0240"),
    ("United Airlines\t016 742990 0240", "UNITED TICKET XXXXXXXXX0240"),
    ("AMERICAN AIR0017429900239", "AMERICAN AIR TICKET XXXXXXXXX0239"),
    ("American  Air 001 7429900239", "AMERICAN AIR TICKET XXXXXXXXX0239"),
    ("American Airlines\t001742990 0239", "AMERICAN AIR TICKET XXXXXXXXX0239"),
    ("American0017429900239", "AMERICAN AIR TICKET XXXXXXXXX0239"),
    ("SOUTHWES 5260000000002", "SOUTHWEST TICKET XXXXXXXXX0002"),
    ("Southwest  5260000000002", "SOUTHWEST TICKET XXXXXXXXX0002"),
])
def test_clean_text_masks_known_airline_tickets(description, masked):
    assert clean_text(description, "Description", 255, airline_ticket=True) == masked
    assert clean_text(masked, "Description", 255, airline_ticket=True) == masked


@pytest.mark.parametrize("description", [
    "Airline purchase 0167429900240",
    "Sample merchant 4111 1111 1111 1111",
    "Sample merchant 1234567890123456789",
    "NOTUNITED 0167429900240",
    "AMERICAN AIR0167429900240",
    "UNITED 0167429900240123",
    "UNITED 0167429900240-123",
    "UNITED 0167429900240 / Ref 4111111111111111",
])
def test_airline_ticket_option_still_rejects_possible_full_card_numbers(description):
    with pytest.raises(InputError, match=r"^Description appears to contain a full card number\.$"):
        clean_text(description, "Description", 255, airline_ticket=True)


def test_airline_ticket_import_masks_and_matches_across_sources(app, ledger, caplog):
    browser, token, household, card = ledger
    csv_data = extra_activity(
        "1234,12/06/2026,12/07/2026,UNITED 0167429900240,Travel,Sale,-10.00,Discard this memo",
        "1234,12/06/2026,12/07/2026,AMERICAN AIR0017429900239,Travel,Sale,-20.00,",
        "1234,12/06/2026,12/07/2026,SOUTHWES 5260000000002,Travel,Sale,-30.00,",
    )
    masks = ["UNITED TICKET XXXXXXXXX0240", "AMERICAN AIR TICKET XXXXXXXXX0239", "SOUTHWEST TICKET XXXXXXXXX0002"]
    numbers = ["0167429900240", "0017429900239", "5260000000002"]
    response = preview(browser, token, card, csv_data)
    assert response.status_code == 302
    page = browser.get(response.location)
    assert page.status_code == 200
    with app.app_context():
        batch = ImportBatch.query.one()
        assert batch.mapping_version == "chase-activity-v3"
        assert [row["description"] for row in batch.preview["rows"]] == masks
        assert [row["merchant"] for row in batch.preview["rows"]] == masks
        preview_json = json.dumps(batch.preview)
        assert CardTransaction.query.count() == 0
    assert "Discard this memo" not in preview_json
    assert confirm(browser, token, response.location).status_code == 302
    activity = browser.get(f"/perkfolio?household={household}&card={card}")
    with app.app_context():
        assert ImportBatch.query.one().preview is None
        transactions = CardTransaction.query.order_by(CardTransaction.source_row).all()
        assert [(row.description, row.merchant) for row in transactions] == [(mask, mask) for mask in masks]

    rewards = """United Airlines  016 7429900240
Dec 6, 2026
3x earn
30 pts
$10.00
American Airlines0017429900239
Dec 6, 2026
3x earn
60 pts
$20.00
"""
    reward_page = preview_rewards(browser, token, card, rewards)
    signed_preview = reward_preview_token(reward_page)
    signer = URLSafeTimedSerializer(app.secret_key, salt=f"perkfolio.chase-rewards:1:{card}")
    assert [row[1] for row in signer.loads(signed_preview)["fields"]] == masks[:2]
    assert reward_page.data.count(b"Exact transaction date") == 2
    result = confirm_rewards(browser, token, card, signed_preview, follow_redirects=True)
    assert "Added 2 · 0 duplicate · 2 matched" in result.get_data(as_text=True)
    submit_evidence(browser, token, card, "2026-12-06,Southwest 526 0000000002,purchase,30.00,90,3")
    with app.app_context():
        matches = RewardMatch.query.order_by(RewardMatch.transaction_id).all()
        assert ObservedReward.query.count() == len(matches) == 3
        for match, mask in zip(matches, masks, strict=True):
            assert match.transaction.merchant == match.evidence.description == match.evidence.merchant == mask
            assert match.merchant_equal and match.method == "transaction_date"

    assert "/import/" not in preview(browser, token, card, csv_data).location
    repeated_data = csv_data.replace(b"UNITED 016", b"United Airlines016 ").replace(b"AMERICAN AIR001", b"American001 ")
    repeated = preview(browser, token, card, repeated_data)
    duplicate_page = browser.get(repeated.location)
    assert b"3 duplicate candidates" in duplicate_page.data
    assert duplicate_page.data.count(b"Same normalized transaction exists") == 3
    assert confirm(browser, token, repeated.location).status_code == 400
    second_rewards = preview_rewards(browser, token, card, rewards)
    assert second_rewards.data.count(b"Duplicate already imported") == 2
    with app.app_context():
        assert CardTransaction.query.count() == 3

    rejected = preview(browser, token, card, csv_data.replace(b"UNITED 0167429900240", b"UNITED 4111111111111111"))
    assert rejected.status_code == 400
    assert b"Description appears to contain a full card number." in rejected.data
    visible = "\n".join([preview_json, caplog.text, *(response.get_data(as_text=True) for response in (
        page, activity, reward_page, result, duplicate_page, rejected,
    ))])
    assert all(number not in visible for number in [*numbers, "4111111111111111"])
    assert all(mask.encode() in page.data and mask.encode() in activity.data for mask in masks)


@pytest.mark.parametrize("rewards", [
    CHASE_REWARDS,
    "\r\n\r\n".join(f"  {line}\t " for line in CHASE_REWARDS.splitlines()),
    CHASE_REWARDS.replace("Show more transaction details\n", ""),
])
def test_chase_rewards_exact_fixture(rewards):
    rows = parse_rewards_text(rewards)
    assert [row["activity_date"].isoformat() for row in rows] == [
        "2026-11-27", "2026-11-23", "2026-11-21", "2026-11-19",
        "2026-11-16", "2026-11-16", "2026-10-23", "2026-09-23",
    ]
    assert Counter(row["kind"] for row in rows) == {"purchase": 7, "transfer": 1}
    assert rows[0] == {
        "activity_date": date(2026, 11, 27), "description": "Combine points", "merchant": "COMBINE POINTS",
        "kind": "transfer", "amount": None, "points": Decimal("-4852.00"), "multiplier": None, "unit": "points",
        "posting_status": "posted",
    }
    comcast = [row for row in rows if row["merchant"] == "COMCAST XFINITY"]
    assert [row["points"] for row in comcast] == [Decimal("330.00")] * 3
    assert all(row["description"] == "COMCAST / XFINITY" and row["multiplier"] == Decimal("3") for row in comcast)
    lyft = [row for row in rows if row["merchant"].startswith("LYFT ")]
    assert [row["points"] for row in lyft] == [Decimal("399.60"), Decimal("897.50"), Decimal("845"), Decimal("419.25")]
    assert all(row["multiplier"] == Decimal("5") for row in lyft)
    assert sum(row["points"] for row in lyft) == Decimal("2561.35")
    assert sum(row["points"] for row in rows if row["kind"] == "purchase") == Decimal("3551.35")
    assert [(row["merchant"], row["amount"]) for row in rows[1:]] == [
        (row["merchant"], abs(Decimal(row["original_amount"])))
        for row in parse_activity(REWARD_TRANSACTIONS, "1234")[1]
    ]


def test_chase_rewards_formatted_amount_refund_and_adjustment():
    rows = parse_rewards_text("""Example Shop
September 5, 2026
1.5× earn
1,851.84 points
$1,234.56
Example Shop
Sep 7, 2026
−1,851.84 pts
-$1,234.56
Points adjustment
Sep 8, 2026
-12.50 pts
""")
    assert [row["kind"] for row in rows] == ["purchase", "refund", "adjustment"]
    assert [row["amount"] for row in rows] == [Decimal("1234.56"), Decimal("1234.56"), None]
    assert [row["points"] for row in rows] == [Decimal("1851.84"), Decimal("-1851.84"), Decimal("-12.50")]
    assert [row["multiplier"] for row in rows] == [Decimal("1.5"), None, None]


@pytest.mark.parametrize(("bad_block", "message"), [
    ("Mystery Shop\nNov 18 2026\n1 pts\n$1.00", "Chase activity date"),
    ("Mystery Shop\nNov 31, 2026\n1 pts\n$1.00", "valid date"),
    ("Mystery Shop\nNov 18, 2026\n3x earn", "reported points"),
    ("Mystery Shop\nNov 18, 2026\n1.234 pts\n$1.00", "too many decimal places"),
    ("Mystery Shop\nNov 18, 2026\n1 pts\n$12,34", "valid dollar amount"),
    ("Mystery Shop\nNov 18, 2026\n1 pts", "Include a dollar amount"),
    ("Points adjustment\nNov 18, 2026\n1 pts\n$1.00", "empty for account activity"),
    ("4111 1111 1111 1111\nNov 18, 2026\n1 pts\n$1.00", "full card number"),
    ("2 pts", "merchant or activity description"),
])
def test_chase_rewards_reports_malformed_entry(bad_block, message):
    with pytest.raises(InputError, match=rf"Chase rewards entry 2\. .*{message}"):
        parse_rewards_text("Combine points\nNov 27, 2026\n-4,852 pts\nPosted activity\n" + bad_block)


def test_chase_rewards_limits():
    with pytest.raises(InputError, match="characters"):
        parse_rewards_text("a" * (MAX_EVIDENCE_TEXT + 1))
    with pytest.raises(InputError, match=rf"up to {MAX_EVIDENCE_ROWS}"):
        parse_rewards_text("Combine points\nNov 27, 2026\n-4,852 pts\n" * (MAX_EVIDENCE_ROWS + 1))


def test_chase_rewards_preview_confirm_and_repeat(app, ledger):
    browser, token, household, card = ledger
    import_csv(browser, token, card, REWARD_TRANSACTIONS)
    assert browser.get(f"/perkfolio?card={card}").status_code == 200
    with browser.session_transaction() as session:
        original_session = dict(session)
    with app.app_context():
        engine = db.engine
    statements = []

    def record_statement(_connection, _cursor, sql, _params, _context, _many):
        statements.append(sql.lstrip().split(maxsplit=1)[0].upper())

    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        page = preview_rewards(browser, token, card)
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
    pending = reward_preview_token(page)
    assert statements and set(statements) == {"SELECT"}
    assert page.headers["Cache-Control"] == "private, no-store"
    assert b"8 entries" in page.data
    assert page.data.count(b"Exact transaction date") == 6
    assert page.data.count(b"Exact post date") == 1
    assert b"Account transfer" in page.data and b"-4,852.00" in page.data
    assert page.data.count("3× calculated".encode()) == 3
    assert page.data.count("5× calculated".encode()) == 4
    assert b"Expected points difference" not in page.data
    with browser.session_transaction() as session:
        assert dict(session) == original_session
    with app.app_context():
        assert ObservedReward.query.count() == RewardMatch.query.count() == ReviewItem.query.count() == 0

    result = confirm_rewards(browser, token, card, pending, follow_redirects=True)
    assert result.status_code == 200
    assert "Added 8 · 0 duplicate · 7 matched · 0 unmatched · 1 account activity" in result.get_data(as_text=True)
    assert b"Reward matches" in result.data and b"No unresolved differences" in result.data
    _assert_matched(app, card, parse_rewards_text(CHASE_REWARDS))
    activity = browser.get(f"/perkfolio?household={household}&card={card}")
    assert activity.data.count(b"<strong>3,551.35</strong>") == 2
    assert b"<strong>0.00</strong>" in activity.data and b"4,852" not in activity.data
    with app.app_context():
        assert {row.source for row in ObservedReward.query} == {"chase_rewards_text"}

    repeated = preview_rewards(browser, token, card)
    assert repeated.data.count(b"Duplicate already imported") == 8
    result = confirm_rewards(browser, token, card, reward_preview_token(repeated), follow_redirects=True)
    assert "Added 0 · 8 duplicate · 0 matched · 0 unmatched · 0 account activity" in result.get_data(as_text=True)
    with app.app_context():
        assert ObservedReward.query.count() == 8
        assert RewardMatch.query.count() == 7


def test_chase_rewards_match_rank_ambiguity_missing_and_variance(app, ledger):
    browser, token, _, card = ledger
    tied = "1234,11/17/2026,11/18/2026,Tied shop,General,Sale,-8.00,"
    import_csv(browser, token, card, extra_activity(
        tied, tied,
        "1234,11/18/2026,11/19/2026,Ranked shop,General,Sale,-12.00,",
        "1234,11/17/2026,11/18/2026,RANKED SHOP,General,Sale,-12.00,",
        "1234,11/18/2026,11/19/2026,Ranked shop,General,Return,12.00,",
        "1234,11/15/2026,11/16/2026,Nearby shop,General,Sale,-10.00,",
        "1234,11/14/2026,11/15/2026,Nearby shop,General,Sale,-10.00,",
        "1234,11/07/2026,11/08/2026,Too far,General,Sale,-14.20,",
    ))
    rewards = """Tied shop
Nov 17, 2026
8 pts
$8.00
Too far
Nov 18, 2026
14.20 pts
$14.20
Ranked shop
Nov 18, 2026
10x earn
120 pts
$12.00
Ranked shop
Nov 18, 2026
-12 pts
$12.00
Nearby shop
Nov 17, 2026
10.01 pts
$10.00
"""
    page = preview_rewards(browser, token, card, rewards)
    pending = reward_preview_token(page)
    assert page.data.count(b"Ambiguous exact match") == 2 and b"No match found" in page.data
    assert page.data.count(b"Exact transaction date") == 1
    assert page.data.count(b"Potential match") == 3
    with app.app_context():
        ranked = CardTransaction.query.filter_by(merchant="RANKED SHOP", kind="purchase",
                                                 transaction_date=date(2026, 11, 18)).one().id
    result = confirm_rewards(browser, token, card, pending, follow_redirects=True,
                             match_1="unmatched", match_3=ranked, match_5="unmatched")
    assert "Added 5 · 0 duplicate · 2 matched · 3 unmatched · 0 account activity" in result.get_data(as_text=True)
    assert b"Needs review" in result.data
    with app.app_context():
        matches = {match.evidence.kind + match.evidence.merchant: match for match in RewardMatch.query}
        selected = matches["purchaseRANKED SHOP"]
        assert selected.method == "manual" and selected.transaction_id == ranked
        assert selected.confirmed_by == 1 and selected.override_reason == "Confirmed during rewards import preview."
        assert selected.merchant_equal and selected.amount_difference == Decimal("0.00")
        assert (selected.date_difference, selected.post_date_difference) == (0, -1)
        assert selected.transaction.calculation.total == Decimal("12.00")
        assert selected.evidence.points == Decimal("120.00")
        assert matches["refundRANKED SHOP"].transaction.kind == "refund"
        assert "purchaseNEARBY SHOP" not in matches
        assert {item.cause for item in reconciliation.active_reviews(card).values()} == {
            "ambiguous_match", "missing_transaction", "potential_match", "unexplained",
        }


def test_chase_rewards_competing_claims_and_fresh_confirmation(app, ledger):
    browser, token, _, card = ledger
    rewards = "Example Shop\nNov 18, 2026\n10 pts\n$10.00\n"
    initial = preview_rewards(browser, token, card, rewards)
    assert b"No match found" in initial.data
    import_csv(browser, token, card, extra_activity("1234,11/18/2026,11/19/2026,Example Shop,General,Sale,-10.00,"))
    competing = preview_rewards(browser, token, card, rewards * 2)
    assert competing.data.count(b"Ambiguous exact match") == 2
    result = confirm_rewards(browser, token, card, reward_preview_token(initial))
    assert result.status_code == 409 and b"Available matches changed" in result.data
    with app.app_context():
        transaction = CardTransaction.query.one().id
        assert ObservedReward.query.count() == RewardMatch.query.count() == 0
    rejected = confirm_rewards(browser, token, card, reward_preview_token(competing),
                               match_1=transaction, match_2=transaction)
    assert rejected.status_code == 400 and b"Choose each transaction for only one evidence entry" in rejected.data
    result = confirm_rewards(browser, token, card, reward_preview_token(competing), follow_redirects=True,
                             match_1="unmatched", match_2="unmatched")
    assert "Added 2 · 0 duplicate · 0 matched · 2 unmatched · 0 account activity" in result.get_data(as_text=True)
    with app.app_context():
        assert ObservedReward.query.count() == 2
        assert RewardMatch.query.count() == 0
        assert {item.cause for item in reconciliation.active_reviews(card).values()} == {"ambiguous_match"}


def candidate_ids(page, name):
    return [int(value) for value in re.findall(rf'type="radio" name="{name}" value="([0-9]+)"',
                                               page.get_data(as_text=True))]


def test_potential_candidates_share_score_order_and_require_an_explicit_choice(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity(
        "1234,11/17/2026,11/17/2026,Riverside Coffee,General,Sale,-10.00,",
        "1234,11/18/2026,11/18/2026,Riverside Coffee Co,General,Sale,-10.00,",
        "1234,11/18/2026,11/18/2026,Riverside Coffee,General,Sale,-10.25,",
        "1234,11/14/2026,11/15/2026,Riverside Coffee,General,Sale,-10.40,",
        "1234,11/18/2026,11/18/2026,Different Hardware,General,Sale,-10.00,",
        "1234,11/18/2026,11/18/2026,Riverside Coffee,General,Return,10.00,",
    ))
    rewards = "Riverside Coffee\nNov 18, 2026\n10 pts\n$10.00\n"
    page = preview_rewards(browser, token, card, rewards)
    pending = reward_preview_token(page)
    with app.app_context():
        transactions = CardTransaction.query.order_by(CardTransaction.source_row).all()
        best, similar, amount, below_cutoff, unrelated, refund = [transaction.id for transaction in transactions]
    assert candidate_ids(page, "match_1") == [best, similar, amount]
    assert b"Exact match" not in page.data and b"Potential match" in page.data
    assert b"Amount difference $0.25" in page.data and b"2026-11-17 posted" in page.data
    assert b"Leave unmatched for review" in page.data
    assert not re.search(rb'<input type="radio"[^>]*\bchecked\b', page.data)

    missing = confirm_rewards(browser, token, card, pending)
    assert missing.status_code == 400 and b"for every potential match" in missing.data
    assert candidate_ids(missing, "match_1") == [best, similar, amount]
    for invalid in (below_cutoff, unrelated, refund):
        rejected = confirm_rewards(browser, token, card, pending, match_1=invalid)
        assert rejected.status_code == 400 and b"Choose a transaction shown for this evidence entry" in rejected.data
    with app.app_context():
        assert ObservedReward.query.count() == RewardMatch.query.count() == 0

    saved = confirm_rewards(browser, token, card, pending, match_1="unmatched", follow_redirects=True)
    assert b"1 unmatched" in saved.data and b"Potential transaction requires confirmation" in saved.data
    with app.app_context():
        evidence = ObservedReward.query.one()
        assert evidence.match is None
        path = f"/perkfolio/cards/{card}/evidence/{evidence.id}/match"
    manual = browser.get(path)
    assert candidate_ids(manual, "candidate") == [best, similar, amount]
    assert b"Description similarity" in manual.data and b"Score" in manual.data
    picked = browser.post(path, data=dict(csrf_token=token, action="match", candidate=amount, reason="Receipt checked"))
    assert picked.status_code == 302
    with app.app_context():
        match = RewardMatch.query.one()
        assert match.method == "manual" and match.transaction_id == amount
        assert match.amount_difference == Decimal("-0.25") and match.merchant_equal


def test_potential_preview_rejects_candidate_matched_after_preview(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity("1234,11/17/2026,11/17/2026,Garden Cafe,General,Sale,-10.00,"))
    rewards = "Garden Cafe\nNov 18, 2026\n10 pts\n$10.00\n"
    page = preview_rewards(browser, token, card, rewards)
    candidate, = candidate_ids(page, "match_1")
    submit_evidence(browser, token, card, "2026-11-17,Garden Cafe,purchase,10.00,10,")
    rejected = confirm_rewards(browser, token, card, reward_preview_token(page), match_1=candidate)
    assert rejected.status_code == 409 and b"Available matches changed" in rejected.data
    assert b"No match found" in rejected.data and candidate_ids(rejected, "match_1") == []
    with app.app_context():
        assert ObservedReward.query.count() == 1 and RewardMatch.query.one().method == "transaction_date"


def test_csv_import_after_evidence_suggests_review_and_can_later_link_an_exact_match(app, ledger):
    browser, token, _, card = ledger
    rewards = "Garden Cafe\nNov 18, 2026\n10 pts\n$10.00\n"
    submit_evidence(browser, token, card, "2026-11-18,Garden Cafe,purchase,10.00,10,")
    with app.app_context():
        evidence_id = ObservedReward.query.one().id
        assert reconciliation.active_reviews(card)[f"match:evidence:{evidence_id}"].cause == "missing_transaction"

    import_csv(browser, token, card, extra_activity("1234,11/16/2026,11/17/2026,Garden Cafe,General,Sale,-10.00,"))
    with app.app_context():
        cause = reconciliation.active_reviews(card)[f"match:evidence:{evidence_id}"].cause
        assert cause == "potential_match" and RewardMatch.query.count() == 0
        candidate_id = CardTransaction.query.one().id
    manual = browser.get(f"/perkfolio/cards/{card}/evidence/{evidence_id}/match")
    assert candidate_ids(manual, "candidate") == [candidate_id]
    assert b"Duplicate evidence" in preview_rewards(browser, token, card, rewards).data

    import_csv(browser, token, card, extra_activity("1234,11/18/2026,11/19/2026,Garden Cafe,General,Sale,-10.00,"))
    with app.app_context():
        match = RewardMatch.query.one()
        assert match.evidence_id == evidence_id and match.method == "transaction_date"
        assert match.transaction_id != candidate_id
        assert not reconciliation.active_reviews(card)


def test_leave_unmatched_stays_eligible_and_reconciliation_preserves_existing_assignments(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity(
        "1234,11/16/2026,11/17/2026,Garden Cafe,General,Sale,-10.00,",
        "1234,11/14/2026,11/15/2026,Older Bookstore,General,Sale,-8.00,",
    ))
    submit_evidence(browser, token, card, "2026-11-15,Older Bookstore,purchase,8.00,8,")
    with app.app_context():
        match = RewardMatch.query.one()
        match.method, match.date_difference, match.post_date_difference = "date_tolerance", 2, 1
        match.evidence.activity_date = date(2026, 11, 16)
        existing_id = match.id
        db.session.commit()

    rewards = "Garden Cafe\nNov 18, 2026\n10 pts\n$10.00\n"
    pending = reward_preview_token(preview_rewards(browser, token, card, rewards))
    assert confirm_rewards(browser, token, card, pending, match_1="unmatched").status_code == 302
    with app.app_context():
        assert ObservedReward.query.filter_by(merchant="GARDEN CAFE").one().match is None
        assert RewardMatch.query.one().id == existing_id
    import_csv(browser, token, card, extra_activity("1234,11/18/2026,11/19/2026,Garden Cafe,General,Sale,-10.00,"))
    with app.app_context():
        assert ObservedReward.query.filter_by(merchant="GARDEN CAFE").one().match.method == "transaction_date"
        prior = db.session.get(RewardMatch, existing_id)
        assert prior.method == "date_tolerance" and (prior.date_difference, prior.post_date_difference) == (2, 1)


def test_signed_preview_compares_legacy_and_masked_tickets_without_exposing_legacy_number(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity(
        "1234,12/06/2026,12/07/2026,UNITED 0167429900240,Travel,Sale,-10.00,",
        "1234,12/06/2026,12/07/2026,UNITED 0167429900240,Travel,Sale,-20.00,",
    ))
    legacy = "UNITED 0167429900240"
    with app.app_context():
        for transaction in CardTransaction.query:
            transaction.description = transaction.merchant = legacy
        db.session.commit()
    rewards = (
        "United Airlines 016 7429900240\nDec 7, 2026\n30 pts\n$10.00\n"
        "United 0167429900239\nDec 7, 2026\n60 pts\n$20.00\n"
    )
    page = preview_rewards(browser, token, card, rewards)
    pending = reward_preview_token(page)
    assert page.data.count(b"Exact post date match") == 1
    assert page.data.count(b"Potential match") == 1
    assert b"UNITED TICKET XXXXXXXXX0240" in page.data and b"UNITED TICKET XXXXXXXXX0239" in page.data
    assert b"0167429900240" not in page.data and b"0167429900239" not in page.data
    assert confirm_rewards(browser, token, card, pending, match_2="unmatched").status_code == 302
    with app.app_context():
        match = RewardMatch.query.one()
        assert match.method == "post_date" and match.merchant_equal
        assert match.transaction.merchant == legacy and match.evidence.merchant == "UNITED TICKET XXXXXXXXX0240"
        assert ObservedReward.query.filter_by(merchant="UNITED TICKET XXXXXXXXX0239").one().match is None
        path = f"/perkfolio/cards/{card}/evidence/{match.evidence_id}/match"
    review = browser.get(path)
    assert b"UNITED TICKET XXXXXXXXX0240" in review.data and b"0167429900240" not in review.data


def test_chase_rewards_authorization_csrf_and_confirmation_validation(app, ledger):
    browser, token, household, card = ledger
    pending = reward_preview_token(preview_rewards(browser, token, card))
    other, other_token = login(app, user=2)
    assert preview_rewards(other, other_token, card).status_code == 404
    assert confirm_rewards(other, other_token, card, pending).status_code == 404
    assert preview_rewards(browser, "", card).status_code == 403
    assert confirm_rewards(browser, "", card, pending).status_code == 403
    assert confirm_rewards(browser, token, card, pending + "x").status_code == 400
    malformed = preview_rewards(browser, token, card, "Example Shop\nNov 18, 2026")
    assert malformed.status_code == 400 and b"Chase rewards entry 1" in malformed.data
    assert browser.post(f"/perkfolio/households/{household}", data={
        "csrf_token": token, "action": "user", "username": "household-partner",
    }).status_code == 302
    partner, partner_token = login(app, user=3)
    assert preview_rewards(partner, partner_token, card).status_code == 200
    assert confirm_rewards(partner, partner_token, card, pending).status_code == 400
    signer = URLSafeTimedSerializer(app.secret_key, salt=f"perkfolio.chase-rewards:1:{card}")
    invalid = signer.dumps({"fields": [["2026-11-18", "Example Shop", "purchase", "10.00", "NaN", "", "points"]],
                            "candidates": "invalid"})
    assert b"Enter a valid decimal for observed points" in confirm_rewards(browser, token, card, invalid).data
    with app.app_context():
        assert ObservedReward.query.count() == RewardMatch.query.count() == 0


def test_activity_type_filters_keep_eligible_reward_totals(app, ledger):
    browser, token, household, card = ledger
    import_csv(browser, token, card)
    submit_evidence(browser, token, card)
    submit_evidence(browser, token, card, "2026-07-10,Test return,refund,3.05,-3.05,1")
    url = f"/perkfolio?household={household}&card={card}"
    default = browser.get(url).get_data(as_text=True)
    assert '<option value="rewards" selected>' in default
    assert "Sample ACH payment" not in default and "Test membership fee" not in default
    metrics = re.search(r'<section class="pf-metrics".*?</section>', default, re.DOTALL)[0]
    with app.app_context():
        expected = sum(row.calculation.total for row in CardTransaction.query if row.kind in {"purchase", "refund"})
    assert f"<strong>{expected:,.2f}</strong>" in metrics
    assert "<strong>716.70</strong>" in metrics
    assert "<strong>0.00</strong>" in metrics
    counts = Counter(Purchase=20, Refund=3, Payment=9, Fee=1)
    for param, kinds in {
        "rewards": {"Purchase", "Refund"}, "purchase": {"Purchase"}, "refund": {"Refund"},
        "payment": {"Payment"}, "fee": {"Fee"}, "all": set(counts),
    }.items():
        response = browser.get(f"{url}&kind={param}")
        markup = response.get_data(as_text=True)
        assert response.status_code == 200 and f'<option value="{param}" selected>' in markup
        actual = re.findall(r"<summary><span>[^<]*</span><small>[^<]* · ([^<]*)</small>", markup)
        assert Counter(actual) == {kind: counts[kind] for kind in kinds}
        assert metrics in markup
        if param in {"payment", "fee"}:
            assert "Effective multiplier" not in markup
            assert "Recalculate using current rules" not in markup
            assert '<td class="pf-number">0.00</td>' not in markup
    assert browser.get(f"{url}&kind=other").status_code == 400


def test_activity_pagination_retains_both_filters(ledger):
    browser, token, household, card = ledger
    purchases = [
        f"1234,11/18/2026,11/19/2026,Sample merchant {number},General,Sale,-10.00,"
        for number in range(45)
    ]
    import_csv(browser, token, card, extra_activity(
        *purchases, "1234,11/18/2026,11/19/2026,Fee sample,,Fee,-5.00,",
    ))
    filters = {"household": [str(household)], "card": [str(card)], "kind": ["purchase"], "status": ["calculated_only"]}
    first = browser.get(f"/perkfolio?household={household}&card={card}&kind=purchase&status=calculated_only")
    next_url = unescape(re.search(r'href="([^"]+)">Next →</a>', first.get_data(as_text=True))[1])
    assert parse_qs(urlsplit(next_url).query) == {**filters, "page": ["2"]}
    second = browser.get(next_url).get_data(as_text=True)
    assert "Page 2" in second and second.count("<summary><span>Sample merchant") == 5
    assert '<option value="purchase" selected>' in second
    assert '<option value="calculated_only" selected>' in second
    previous = unescape(re.search(r'href="([^"]+)">← Previous</a>', second)[1])
    assert parse_qs(urlsplit(previous).query) == {**filters, "page": ["1"]}
    filter_form = re.search(r'<form[^>]+aria-label="Filter household activity">.*?</form>', second, re.DOTALL)[0]
    assert 'name="page"' not in filter_form


def test_secure_file_and_input_validation(app, ledger):
    browser, token, _, card = ledger
    assert preview(browser, token, card, ACTIVITY, "activity.webp").status_code == 400
    assert preview(browser, token, card, b"a" * (MAX_BYTES + 1)).status_code == 400
    assert preview(browser, token, card, b"a" * (MAX_BYTES + 32 * 1024)).status_code == 413
    assert preview(browser, token, card, ACTIVITY.replace(b"1234,", b"9999,", 1)).status_code == 400
    assert preview(browser, token, card, ACTIVITY.replace(b"1234,", b"4111111111111111,", 1)).status_code == 400
    assert preview(browser, token, card, ACTIVITY.replace(b"Sample ACH payment", b"4111 1111 1111 1111", 1)).status_code == 400
    assert preview(browser, token, card, ACTIVITY.replace(b"-45.63", b"-45.631", 1)).status_code == 400
    assert preview(browser, token, card, ACTIVITY.replace(b"-45.63", b"45.63", 1)).status_code == 400
    with app.app_context():
        assert ImportBatch.query.count() == 0


def _assert_matched(app, card, expected_evidence):
    purchase_evidence = [row for row in expected_evidence if row["kind"] == "purchase"]
    with app.app_context():
        matches = RewardMatch.query.join(CardTransaction).filter(CardTransaction.card_id == card).all()
        assert len(matches) == len(purchase_evidence) == 7
        by_evidence = {(match.evidence.activity_date, match.evidence.merchant, match.evidence.amount): match
                       for match in matches}
        for evidence in purchase_evidence:
            match = by_evidence[evidence["activity_date"], evidence["merchant"], evidence["amount"]]
            transaction, calculation = match.transaction, match.transaction.calculation
            assert transaction.merchant == evidence["merchant"]
            assert transaction.original_amount == -evidence["amount"]
            assert match.amount_difference == Decimal("0") and match.merchant_equal
            assert 0 in (match.date_difference, match.post_date_difference)
            assert calculation.total == match.evidence.points == evidence["points"]
            assert calculation.multiplier == evidence["multiplier"]
            assert calculation.version.label == "Ink Preferred v1"
            assert [component.multiplier for component in calculation.components] == (
                [Decimal("1"), Decimal("2"), Decimal("2")] if evidence["multiplier"] == 5
                else [Decimal("1"), Decimal("2")])
            assert sum(component.points for component in calculation.components) == calculation.total
        assert sum(match.evidence.points for match in matches) == sum(row["points"] for row in purchase_evidence)
        assert all(row.calculation.total == Decimal("0") for row in CardTransaction.query.filter_by(
            card_id=card, kind="payment"))
        assert ObservedReward.query.filter_by(card_id=card, kind="transfer").one().match is None
        assert not reconciliation.active_reviews(card)


def test_full_fixture_import_and_evidence(app, ledger):
    browser, token, household, card = ledger
    preview_path = import_csv(browser, token, card)
    submit_evidence(browser, token, card)
    _assert_matched(app, card, reconciliation.parse_evidence(EVIDENCE))
    page = browser.get(f"/perkfolio?household={household}&card={card}")
    assert b"719.75" in page.data
    assert b"Sample &lt;Retail&gt;" in page.data and b"Sample <Retail>" not in page.data
    assert b"7 confirmed" in page.data
    assert b"-1,700.00" not in page.data
    page = browser.get(f"/perkfolio/cards/{card}/reconcile")
    assert b"Exact post date" in page.data and b"Exact transaction date" in page.data
    assert b"Account activity" in page.data and b"-1,700.00" in page.data
    assert browser.get(preview_path).status_code == 302
    with app.app_context():
        batch = ImportBatch.query.one()
        assert batch.confirmed_at and batch.created_at and batch.preview is None
        assert batch.filename == "activity.csv" and batch.file_hash == sha256(ACTIVITY).hexdigest()
        assert batch.mapping_version == "chase-activity-v3"
        assert (batch.row_count, batch.imported_count, batch.duplicate_count) == (33, 33, 0)
        assert db.session.execute(text(
            "select typeof(original_amount) from perkfolio_transactions limit 1")).scalar() == "integer"
        ddl = str(CreateTable(CardTransaction.__table__).compile(dialect=mysql.dialect()))
        assert re.search(r"original_amount (DECIMAL|NUMERIC)\(16, 2\)", ddl)
        assert isinstance(CardTransaction.query.first().original_amount, Decimal)


def test_idempotent_file_import_evidence_and_cancelled_preview(app, ledger):
    browser, token, _, card = ledger
    first = preview(browser, token, card)
    second = preview(browser, token, card)
    assert confirm(browser, token, first.location).status_code == 302
    assert confirm(browser, token, second.location).status_code == 302
    assert "/import/" not in preview(browser, token, card).location
    changed_file = ACTIVITY.replace(b"excluded from persistence", b"not stored")
    response = preview(browser, token, card, changed_file)
    markup = browser.get(response.location).get_data(as_text=True)
    assert "33 duplicate candidates" in markup and "Fixture memo" not in markup
    assert not re.findall(r'name="rows" value="([0-9]+)"[^>]* checked', markup)
    assert browser.post(response.location, data={"csrf_token": token, "action": "cancel"}).status_code == 302
    assert browser.get(response.location).status_code == 410
    submit_evidence(browser, token, card)
    submit_evidence(browser, token, card)
    with app.app_context():
        assert CardTransaction.query.count() == 33
        assert ObservedReward.query.count() == 8
        assert RewardMatch.query.count() == 7
        assert [batch.state for batch in ImportBatch.query.order_by(ImportBatch.id)] == ["confirmed", "duplicate", "cancelled"]
        assert all(batch.preview is None for batch in ImportBatch.query)


def test_pre_open_validation_and_preview_updates(app):
    browser, token = login(app)
    _, card = create_card(app, browser, token, opened="2026-11-01")
    raw = extra_activity("1234,10/30/2026,10/31/2026,Old Shop,Other,Sale,-10.00,")
    pending = preview(browser, token, card, raw)
    assert b"Predates account start" in browser.get(pending.location).data
    assert b"Confirm the date override" in confirm(browser, token, pending.location).data
    assert confirm(browser, token, pending.location, enabled=True).status_code == 302
    assert browser.get(f"/perkfolio?card={card}").status_code == 200
    with app.app_context():
        assert CardTransaction.query.one().pre_open_override


def test_ambiguous_and_unmatched_evidence_can_be_resolved_manually(app, ledger):
    browser, token, _, card = ledger
    row = "1234,11/17/2026,11/19/2026,LYFT *DEMO,Travel,Sale,-8.59,"
    response = preview(browser, token, card, extra_activity(row, row))
    assert b"Identical row in this export" in browser.get(response.location).data
    assert confirm(browser, token, response.location).status_code == 302
    submit_evidence(browser, token, card, """2026-11-17, Lyft Demo, purchase, 8.59, 42.95, 5
2026-11-17, Missing Merchant, purchase, 14.20, 14.20, 1""")
    with app.app_context():
        assert RewardMatch.query.count() == 0
        items = reconciliation.active_reviews(card)
        assert {item.cause for item in items.values()} == {"ambiguous_match", "missing_transaction"}
        assert sum(item.cause == "ambiguous_match" for item in items.values()) == 3
        evidence = ObservedReward.query.filter_by(merchant="LYFT DEMO").one().id
        transaction = CardTransaction.query.order_by(CardTransaction.id.desc()).first().id
    path = f"/perkfolio/cards/{card}/evidence/{evidence}/match"
    assert b"Nearby transactions" in browser.get(path).data
    assert browser.post(path, data=dict(csrf_token=token, action="match", candidate=transaction,
                                       reason="Issuer receipt reference verified")).status_code == 302
    with app.app_context():
        match = RewardMatch.query.one()
        assert (match.transaction_id, match.method, match.confirmed_by) == (transaction, "manual", 1)
        assert match.override_reason == "Issuer receipt reference verified"
        assert len(reconciliation.active_reviews(card)) == 1
    assert browser.post(path, data=dict(csrf_token=token, action="clear")).status_code == 302
    with app.app_context():
        assert RewardMatch.query.count() == 0
        assert len(reconciliation.active_reviews(card)) == 2


def test_statement_totals_do_not_confirm_transactions_and_detect_new_variance(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card, extra_activity(
        "1234,11/18/2026,11/19/2026,LYFT *STATION,Travel,Sale,-10.01,",
        "1234,11/24/2026,11/25/2026,COMCAST *TEST,Bills & Utilities,Sale,-20.19,",
        "1234,11/24/2026,11/26/2026,Next Cycle,General,Sale,-20.19,",
    ))
    assert statement(browser, token, card, total="110.63", base="30.20", category="60.40", other="20.02").status_code == 302
    with app.app_context():
        cycle = ReconciliationCycle.query.one()
        assert cycle.status == "statement_reconciled"
        assert RewardMatch.query.count() == 0
        assert {bucket.kind: bucket.expected for bucket in cycle.buckets} == {
            "total": Decimal("110.62"), "base": Decimal("30.20"), "category": Decimal("60.40"),
            "other": Decimal("20.02"),
        }
        statuses = {row.description: reconciliation.transaction_status(row, {cycle.closing_on: cycle}, {})
                    for row in CardTransaction.query}
        assert statuses["Next Cycle"] == "calculated_only"
        assert statuses["LYFT *STATION"] == statuses["COMCAST *TEST"] == "statement_reconciled"
    assert b"Statement reconciled" in browser.get(f"/perkfolio/cards/{card}/reconcile").data
    import_csv(browser, token, card, extra_activity("1234,11/24/2026,11/25/2026,Missing,General,Sale,-2.00,"))
    with app.app_context():
        assert ReconciliationCycle.query.one().status == "needs_review"
        assert ReviewItem.query.filter_by(card_id=card, resolved_at=None).count() == 2


def test_effective_versions_overrides_and_explicit_recalculation(app, ledger):
    browser, token, _, card = ledger
    old = "1234,11/17/2026,11/18/2026,LYFT *ARCHIVE,Travel,Sale,-8.09,"
    import_csv(browser, token, card, extra_activity(old))
    with app.app_context():
        stored = CardTransaction.query.one()
        assert stored.calculation.total == Decimal("40.45")
        original_version = stored.calculation.version_id
        product = CardProduct.query.filter_by(code=INK_PREFERRED).one()
        new_version = ProductVersion(product_id=product.id, label="Ink Preferred v2", effective_from=date(2026, 11, 1))
        db.session.add(EarningRule(version=new_version, code="base", label="New base", component="base",
                                   multiplier=Decimal("2"), source="Rule test"))
        db.session.commit()
    new_row = "1234,11/23/2026,11/24/2026,SECOND SHOP,Merchandise & Inventory,Sale,-13.65,"
    import_csv(browser, token, card, extra_activity(new_row))
    with app.app_context():
        stored = CardTransaction.query.filter_by(merchant="LYFT ARCHIVE").one()
        assert stored.calculation.version_id == original_version and stored.calculation.total == Decimal("40.45")
        assert CardTransaction.query.filter_by(merchant="SECOND SHOP").one().calculation.total == Decimal("27.30")
        stored_id = stored.id
    response = browser.post(f"/perkfolio/cards/{card}/rules", data=dict(
        csrf_token=token, merchant="Lyft Archive", category="custom", custom_category="Test category",
        rate="custom", custom_rate="3.2567", effective_from="2026-11-01",
    ))
    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(CardTransaction, stored_id).calculation.total == Decimal("40.45")
    path = f"/perkfolio/cards/{card}/transactions/{stored_id}/recalculate"
    assert browser.post(path, data={"csrf_token": token}).status_code == 302
    with app.app_context():
        stored = db.session.get(CardTransaction, stored_id)
        assert stored.calculation.version_id != original_version
        assert stored.calculation.category == "Test category"
        assert stored.calculation.multiplier == Decimal("3.2567")
        assert stored.calculation.total == Decimal("26.35") and stored.calculation.recalculated_by == 1


def test_household_authorization_flag_and_csrf(app, ledger):
    browser, token, household, card = ledger
    other, other_token = login(app, user=2)
    other_household, other_card = create_card(app, other, other_token, owner=2)
    preview_path = import_csv(browser, token, card)
    submit_evidence(browser, token, card)
    import_csv(other, other_token, other_card)
    with app.app_context():
        target_txn = CardTransaction.query.filter_by(card_id=card).first().id
        evidence = ObservedReward.query.filter_by(card_id=card, kind="purchase").first().id
        other_txn = CardTransaction.query.filter_by(card_id=other_card, kind="purchase").first().id
    path = f"/perkfolio/cards/{card}/evidence/{evidence}/match"
    for url in (preview_path, path, f"/perkfolio?card={card}", f"/perkfolio?household={household}",
                f"/perkfolio/households/{household}/cards/new", f"/perkfolio/households/{household}",
                f"/perkfolio/cards/{card}/reconcile", f"/perkfolio/cards/{card}/rules",
                f"/perkfolio/cards/{card}/import"):
        assert other.get(url).status_code == 404
    assert other.post(f"/perkfolio/cards/{card}/transactions/{target_txn}/recalculate",
                      data={"csrf_token": other_token}).status_code == 404
    assert browser.post(path, data=dict(csrf_token=token, action="match", transaction_id=other_txn,
                                       reason="Cross-household")).status_code == 404
    assert browser.get(f"/perkfolio?household={other_household}&card={card}").status_code == 404
    assert browser.post(f"/perkfolio/households/{household}", data={"action": "member", "name": "Injected"}).status_code == 403
    assert browser.post(f"/perkfolio/households/{household}", data={
        "csrf_token": token, "action": "user", "username": "household-partner",
    }).status_code == 302
    partner, partner_token = login(app, user=3)
    assert partner.get(f"/perkfolio/cards/{card}/reconcile").status_code == 200
    assert partner.post(f"/perkfolio/households/{household}", data={
        "csrf_token": partner_token, "action": "member", "name": "Additional card owner",
    }).status_code == 302
    assert partner.get(preview_path).status_code == 404
    assert app.test_client().get("/perkfolio").status_code == 302
    assert browser.get("/perkfolio").headers["Cache-Control"] == "private, no-store"
    app.config["PERKFOLIO_ENABLED"] = False
    assert browser.get("/perkfolio").status_code == 404


def test_migration_idempotent_and_reversible(app):
    with app.app_context():
        migrate()
        assert CardProduct.query.count() == 5
        assert EarningRule.query.count() == 23
        assert User.query.count() == 3
        downgrade()
        tables = inspect(db.engine).get_table_names()
        assert "users" in tables and not any(table.startswith("perkfolio_") for table in tables)
        migrate()
        assert CardProduct.query.count() == 5


def test_chase_decimal_scale_does_not_accept_binary_float():
    with pytest.raises(TypeError, match="Use Decimal"):
        CardTransaction.__table__.c.original_amount.type.process_bind_param(0.1, mysql.dialect())
    with pytest.raises(InputError):
        parse_activity(ACTIVITY.replace(b"-45.63", b"NaN", 1), "1234")


def test_private_issuer_validation(app):
    source, evidence_path = os.getenv("PERKFOLIO_VALIDATION_CSV"), os.getenv("PERKFOLIO_VALIDATION_EVIDENCE")
    if not source or not evidence_path:
        pytest.skip("Set the two private Perkfolio validation fixture paths.")
    raw = Path(source).read_bytes()
    last_four = next(csv.DictReader(raw.decode("utf-8-sig").splitlines()))["Card"]
    evidence = Path(evidence_path).read_text()
    browser, token = login(app)
    _, card = create_card(app, browser, token, last_four=last_four)
    import_csv(browser, token, card, raw)
    submit_evidence(browser, token, card, evidence)
    _assert_matched(app, card, reconciliation.parse_evidence(evidence))
    with app.app_context():
        assert CardTransaction.query.filter_by(card_id=card).count() == 33
        exact_matches = RewardMatch.query.filter_by(method="transaction_date").count()
        assert exact_matches == 7


def test_incorrect_evidence_can_be_withdrawn_and_corrected(app, ledger):
    browser, token, _, card = ledger
    import_csv(browser, token, card)
    incorrect = "2026-10-12, Comcast Xfinity Test, purchase, 45.63, 135.89, 3"
    submit_evidence(browser, token, card, incorrect)
    with app.app_context():
        evidence = ObservedReward.query.one()
        path = f"/perkfolio/cards/{card}/evidence/{evidence.id}/match"
        assert evidence.match.transaction.calculation.total == Decimal("136.89")
        assert {item.cause for item in reconciliation.active_reviews(card).values()} == {"unexplained"}
    assert browser.post(path, data=dict(csrf_token=token, action="withdraw", reason="Wrong points transcribed")).status_code == 302
    submit_evidence(browser, token, card, incorrect.replace("135.89", "136.89"))
    with app.app_context():
        assert RewardMatch.query.one().evidence.points == Decimal("136.89")
        assert not reconciliation.active_reviews(card)
        assert ObservedReward.query.filter(ObservedReward.withdrawn_at.is_not(None)).one().withdrawn_by == 1
    assert b"Withdrawn" in browser.get(f"/perkfolio/cards/{card}/reconcile").data


def catalog_card(app, browser, token, household, code, suffix, owner_id=None, **overrides):
    with app.app_context():
        product_id = CardProduct.query.filter_by(code=code).one().id
        if owner_id is None:
            owner_id = HouseholdMember.query.filter_by(household_id=household).order_by(HouseholdMember.id).first().id
    fields = dict(csrf_token=token, product=product_id, owner=owner_id, last_four=suffix,
                  opened_on="2020-01-01", closing_day=25, due_day=21, accept_rules="yes")
    fields.update(overrides)
    return browser.post(f"/perkfolio/households/{household}/cards/new", data=fields)


def added_card(response):
    assert response.status_code == 302, response.get_data(as_text=True)
    return int(parse_qs(urlsplit(response.location).query)["card"][0])


def test_catalog_sync_preserves_prior_ledger(app):
    with app.app_context():
        preferred = CardProduct.query.filter_by(code=INK_PREFERRED).one()
        preferred_id = preferred.id
        legacy_rules = {
            row.id: (row.code, row.multiplier, row.effective_from, row.effective_through, row.source)
            for row in EarningRule.query.join(ProductVersion).filter(ProductVersion.product_id == preferred_id)
        }
        # Reproduce a database provisioned with only the Phase 1 catalog.
        extra_versions = ProductVersion.query.filter(ProductVersion.product_id != preferred_id)
        extra_ids = [version.id for version in extra_versions]
        EarningRule.query.filter(EarningRule.version_id.in_(extra_ids)).delete(synchronize_session=False)
        extra_versions.delete(synchronize_session=False)
        CardProduct.query.filter(CardProduct.id != preferred_id).delete(synchronize_session=False)
        RewardProgram.query.filter_by(code="united-mileageplus").delete()
        db.session.commit()

    browser, token = login(app)
    household, card = create_card(app, browser, token, last_four="9639")
    import_csv(browser, token, card, ACTIVITY.replace(b"1234,", b"9639,"))
    submit_evidence(browser, token, card)
    assert browser.post(f"/perkfolio/cards/{card}/rules", data=dict(
        csrf_token=token, merchant="COMCAST XFINITY TEST", category="phone_internet_cable",
        rate="3", effective_from="2026-11-01",
    )).status_code == 302
    before = browser.get(f"/perkfolio?household={household}&card={card}").get_data(as_text=True)
    assert "<strong>719.75</strong>" in before and "<strong>0.00</strong>" in before

    def ledger_rows():
        models = (HouseholdCard, CardRuleOverride, ImportBatch, CardTransaction, RewardCalculation, RewardComponent, ObservedReward,
                  RewardMatch)
        return {
            model: [tuple(getattr(row, column.name) for column in model.__table__.columns)
                    for row in model.query.order_by(model.id)]
            for model in models
        }

    with app.app_context():
        previous = ledger_rows()
        assert len(previous[CardTransaction]) == len(previous[RewardCalculation]) == 33
        assert len(previous[ObservedReward]) == 8 and len(previous[RewardMatch]) == 7
        migrate()
        first_ids = {model: [row.id for row in model.query.order_by(model.id)]
                     for model in (RewardProgram, CardProduct, ProductVersion, EarningRule)}
        migrate()
        assert ledger_rows() == previous
        with pytest.raises(ValueError, match="contains household or ledger data"):
            downgrade()
        assert ledger_rows() == previous
        for model, row_ids in first_ids.items():
            assert [row.id for row in model.query.order_by(model.id)] == row_ids
        assert db.session.get(HouseholdCard, card).product_id == preferred_id
        assert {row.id: (row.code, row.multiplier, row.effective_from, row.effective_through, row.source)
                for row in EarningRule.query.join(ProductVersion).filter(
                    ProductVersion.product_id == preferred_id)} == legacy_rules
        for definition in PRODUCTS:
            product = CardProduct.query.filter_by(code=definition.code).one()
            expected_unit = "miles" if definition.program == "united-mileageplus" else "points"
            assert (product.program.code, product.program.unit) == (definition.program, expected_unit)
            assert adapters_for(product).mapping_version == "chase-activity-v3"
            version = ProductVersion.query.filter_by(product_id=product.id).one()
            assert (version.label, version.effective_from) == (definition.version, definition.start)
            assert {rule.code for rule in version.rules} == {rule.code for rule in definition.rules}
            for rule in version.rules:
                assert isinstance(rule.multiplier, Decimal) and rule.source
                assert (rule.effective_from or version.effective_from) >= version.effective_from
        for table in TABLES:
            assert table.name in str(CreateTable(table).compile(dialect=mysql.dialect()))
    after = browser.get(f"/perkfolio?household={household}&card={card}").get_data(as_text=True)
    summary = r'<section class="pf-metrics".*?</section>'
    assert re.search(summary, before, re.DOTALL)[0] == re.search(summary, after, re.DOTALL)[0]


def test_add_household_portfolio(app, ledger):
    browser, token, household, preferred = ledger
    settings = f"/perkfolio/households/{household}"
    assert browser.post(settings, data=dict(csrf_token=token, action="member", name="Second owner")).status_code == 302
    with app.app_context():
        second_owner = HouseholdMember.query.filter_by(household_id=household, name="Second owner").one().id
    form = browser.get(f"{settings}/cards/new").get_data(as_text=True)
    for product in PRODUCTS:
        assert product.name in form and product.version in form
    for label in ("Chase Ultimate Rewards", "United MileagePlus", "Chase activity CSV", "Chase Rewards Activity text",
                  "Second owner"):
        assert label in form
    cards = {preferred}
    for i, definition in enumerate(PRODUCTS[1:], 2):
        number = f"120{i}"
        cards.add(added_card(catalog_card(app, browser, token, household, definition.code, number)))
        if definition.code in {"chase-freedom-unlimited", "chase-sapphire-preferred"}:
            cards.add(added_card(catalog_card(app, browser, token, household, definition.code, number, second_owner,
                                             reward_enrolled_on="2026-01-05", balance="123.45",
                                             balance_as_of="2026-12-07", welcome_offer="Account offer")))
            assert catalog_card(app, browser, token, household, definition.code, number, second_owner).status_code == 400
    assert len(cards) == 7
    with app.app_context():
        portfolio = HouseholdCard.query.filter_by(household_id=household).all()
        assert len({card.reward_account_id for card in portfolio}) == 7
        assert all(card.reward_account.program_id == card.product.program_id for card in portfolio)
        second_cards = [card for card in portfolio if card.owner_id == second_owner]
        assert {card.reward_account.balance for card in second_cards} == {Decimal("123.45")}
        assert {card.reward_enrolled_on for card in second_cards} == {date(2026, 1, 5)}

    for field, value, expected in (
        ("owner", 999, 404), ("product", 999, 404), ("last_four", "00ab", 400),
        ("opened_on", "2026-02-30", 400), ("product_started_on", "03/25/2026", 400),
        ("reward_enrolled_on", "2026-13-01", 400), ("anniversary_on", "invalid", 400),
        ("closing_day", 0, 400), ("due_day", 32, 400), ("balance", "500", 400),
    ):
        assert catalog_card(app, browser, token, household, INK_PREFERRED, "9898",
                            **{field: value}).status_code == expected
    other, other_token = login(app, user=2)
    assert catalog_card(app, other, other_token, household, INK_PREFERRED, "9898").status_code == 404
    foreign_household, _ = create_card(app, other, other_token, owner=2)
    with app.app_context():
        foreign_owner = HouseholdMember.query.filter_by(household_id=foreign_household).one().id
    assert catalog_card(app, browser, token, household, INK_PREFERRED, "9898", foreign_owner).status_code == 404


def test_chase_csv_all_products_and_scoped_duplicates(app, ledger):
    browser, token, household, preferred = ledger
    assert browser.post(f"/perkfolio/households/{household}", data=dict(
        csrf_token=token, action="member", name="Other cardholder",
    )).status_code == 302
    with app.app_context():
        owner = HouseholdMember.query.filter_by(household_id=household, name="Other cardholder").one().id
    cards = [preferred, *(added_card(catalog_card(app, browser, token, household, product.code, "1234"))
                          for product in PRODUCTS[1:])]
    cards.append(added_card(catalog_card(app, browser, token, household, "chase-sapphire-preferred", "1234", owner)))
    raw = extra_activity("1234,12/08/2026,12/09/2026,LYFT * SYNTHETIC,Travel,Sale,-10.00,")
    for card in cards:
        import_csv(browser, token, card, raw)
        assert preview(browser, token, card, raw).location.endswith(f"card={card}")
        assert preview(browser, token, card, raw.replace(b"1234,", b"9999,")).status_code == 400
    with app.app_context():
        transactions = CardTransaction.query.order_by(CardTransaction.id).all()
        assert len(transactions) == len(cards)
        assert {txn.card_id for txn in transactions} == set(cards)
        assert len({txn.fingerprint for txn in transactions}) == 1
        assert len({batch.file_hash for batch in ImportBatch.query}) == 1
        assert all(txn.occurrence == 1 and txn.transaction_date == date(2026, 12, 8)
                   and txn.post_date == date(2026, 12, 9) and txn.original_amount == Decimal("-10")
                   and txn.eligible_spend == Decimal("10") and txn.issuer_category == "Travel"
                   and txn.source_type == "Sale" for txn in transactions)
        assert [txn.calculation.total for txn in transactions] == list(map(Decimal, ("30", "50", "50", "20", "10", "50")))


@pytest.mark.parametrize("product,merchant,category,on_date,rates,confidence", [
    ("ink-business-preferred", "COMCAST XFINITY", "Bills & Utilities", "2026-11-20", ("1", "2"), "calculated"),
    ("ink-business-preferred", "SHIP CO", "Shipping", "2026-11-20", ("1", "2"), "estimated"),
    ("ink-business-preferred", "HERTZ", "Travel", "2026-11-20", ("1", "2"), "estimated"),
    ("ink-business-preferred", "LYFT", "Travel", "2026-11-21", ("1", "2", "2"), "calculated"),
    ("ink-business-preferred", "LYFT", "Travel", "2026-11-22", ("1", "2"), "calculated"),
    ("ink-business-unlimited", "TEST SHOP", "Food & Drink", "2026-01-01", ("1.5",), "estimated"),
    ("ink-business-unlimited", "LYFT", "Travel", "2026-01-01", ("1.5", "3.5"), "calculated"),
    ("sapphire-preferred", "TEST DINER", "Dining", "2026-01-01", ("1", "2"), "estimated"),
    ("sapphire-preferred", "TEST STREAM", "Top streaming services", "2026-01-01", ("1", "2"), "estimated"),
    ("sapphire-preferred", "TEST EV", "Gas and EV charging", "2026-01-01", ("1", "2"), "estimated"),
    ("sapphire-preferred", "TEST MARKET", "Online Groceries", "2026-01-01", ("1", "2"), "estimated"),
    ("sapphire-preferred", "TEST MARKET", "Groceries", "2026-01-01", ("1",), "estimated"),
    ("sapphire-preferred", "TEST CABIN", "Vacation Homes", "2026-01-01", ("1", "2"), "estimated"),
    ("sapphire-preferred", "TEST STORE", "Travel", "2026-01-01", ("1", "1"), "estimated"),
    ("sapphire-preferred", "TEST STORE", "Chase Travel", "2026-01-01", ("1", "4"), "estimated"),
    ("sapphire-preferred", "LYFT", "Travel", "2026-12-08", ("1", "1", "3"), "calculated"),
    ("sapphire-preferred", "PELOTON", "General Merchandise", "2026-12-08", ("1", "4"), "calculated"),
    ("sapphire-preferred", "PELOTON", "General Merchandise", "2026-12-07", ("1",), "needs_review"),
    ("freedom-unlimited", "TEST DINER", "Restaurants", "2026-01-01", ("1.5",), "estimated"),
    ("freedom-unlimited", "LYFT", "Travel", "2026-01-01", ("1.5", "0.5"), "calculated"),
    ("united-explorer", "SOUTHWEST", "Travel", "2026-04-02", ("1",), "estimated"),
    ("united-explorer", "UNITED AIRLINES", "Travel", "2026-04-02", ("1", "2"), "calculated"),
    ("united-explorer", "TEST HOTEL", "Hotels", "2026-04-02", ("1", "1"), "estimated"),
    ("united-explorer", "TEST DINER", "Restaurants", "2026-04-02", ("1", "1"), "estimated"),
    ("united-explorer", "UNITED AIRLINES", "Travel", "2026-04-01", (), "needs_review"),
    ("united-explorer", "VACATION TRAVEL SERVICE", "Unrecognized", "2026-04-02", ("1",), "estimated"),
])
def test_portfolio_rates(app, product, merchant, category, on_date, rates, confidence):
    with app.app_context():
        item = CardProduct.query.filter_by(code=f"chase-{product}").one()
        card = HouseholdCard(product=item, product_id=item.id)
        transaction = CardTransaction(merchant=merchant, issuer_category=category, kind="purchase",
                                      transaction_date=date.fromisoformat(on_date), original_amount=Decimal("-10"))
        calc = calculate(card, transaction)
        assert tuple(component.multiplier for component in calc.components) == tuple(map(Decimal, rates))
        assert calc.total == sum(map(Decimal, rates)) * 10
        assert calc.confidence == confidence
        assert calc.program_id == item.program_id


@pytest.mark.parametrize("suffix,unit", [
    ("pt", "points"), ("pts", "points"), ("point", "points"), ("POINTS", "points"),
    ("mile", "miles"), ("Miles", "miles"),
])
def test_reward_unit_synonyms(suffix, unit):
    row, = parse_rewards_text(f"Example Shop\nDec 7, 2026\n1 {suffix}\n$1.00")
    assert row["unit"] == unit and row["points"] == Decimal("1.00")


def test_united_miles_preview_confirm_and_unit_scope(app, ledger):
    browser, token, household, preferred = ledger
    united = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567"))
    import_csv(browser, token, united, UNITED_TRANSACTIONS)
    rows = parse_rewards_text(UNITED_REWARDS)
    assert [row["description"] for row in rows][0] == "SHUTTERFLY, INC."
    assert {row["unit"] for row in rows} == {"miles"}
    assert {row["kind"] for row in rows} == {"purchase"}
    assert [row["points"] for row in rows] == list(map(Decimal, ("186.56", "551.56", "33.60", "16.80")))
    assert [row["multiplier"] for row in rows] == list(map(Decimal, ("1", "1", "1", "3")))

    miles_preview = preview_rewards(browser, token, united, UNITED_REWARDS)
    miles_token = reward_preview_token(miles_preview)
    assert b"Expected miles" in miles_preview.data
    assert miles_preview.data.count(b"Exact transaction date") == miles_preview.data.count(b">0.00</td>") == 4
    with app.app_context():
        assert ObservedReward.query.count() == RewardMatch.query.count() == 0
    assert confirm_rewards(browser, token, preferred, miles_token).status_code == 400
    for card, source, expected in ((united, CHASE_REWARDS, b"United MileagePlus accepts miles"),
                                   (preferred, UNITED_REWARDS, b"Chase Ultimate Rewards accepts points")):
        mismatch = preview_rewards(browser, token, card, source)
        assert mismatch.status_code == 400 and expected in mismatch.data
    signer = URLSafeTimedSerializer(app.secret_key, salt=f"perkfolio.chase-rewards:1:{united}")
    invalid = signer.dumps({"fields": [["2026-12-07", "SHUTTERFLY, INC.", "purchase", "186.56", "186.56", "1", "points"]],
                            "candidates": "invalid"})
    rejected = confirm_rewards(browser, token, united, invalid)
    assert rejected.status_code == 400 and b"United MileagePlus accepts miles" in rejected.data
    assert b"Added 4" in confirm_rewards(browser, token, united, miles_token, follow_redirects=True).data
    replay = confirm_rewards(browser, token, united, miles_token)
    assert replay.status_code == 409 and b"Duplicate evidence" in replay.data
    with app.app_context():
        assert ObservedReward.query.count() == RewardMatch.query.count() == 4
        for match in RewardMatch.query:
            transaction = match.transaction
            assert transaction.card_id == match.evidence.card_id == united
            assert transaction.description == match.evidence.description
            assert transaction.calculation.version.label == "United Explorer April 2026"
            assert transaction.calculation.total == match.evidence.points
            assert transaction.calculation.multiplier == match.evidence.multiplier
            assert sum(component.points for component in transaction.calculation.components) == match.evidence.points
        assert not reconciliation.active_reviews(united)


def test_consolidated_activity_filters_and_summaries(app, ledger):
    browser, token, household, preferred = ledger
    assert browser.post(f"/perkfolio/households/{household}", data=dict(
        csrf_token=token, action="member", name="United owner",
    )).status_code == 302
    with app.app_context():
        united_owner = HouseholdMember.query.filter_by(household_id=household, name="United owner").one().id
    united = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567", united_owner))
    import_csv(browser, token, preferred)
    submit_evidence(browser, token, preferred)
    submit_evidence(browser, token, preferred, "2026-12-07,Points adjustment,adjustment,,-2.00,")
    import_csv(browser, token, united, UNITED_TRANSACTIONS)
    confirm_rewards(browser, token, united, reward_preview_token(preview_rewards(browser, token, united, UNITED_REWARDS)))
    base = f"/perkfolio?household={household}"
    default = browser.get(base).get_data(as_text=True)
    rows = default.split('<tbody role="rowgroup">')[1].split("</tbody>")[0]
    assert rows.count('<tr role="row">') == 27
    assert rows.count("SHUTTERFLY, INC.") == 1
    assert rows.index("SHUTTERFLY, INC.") < rows.index("HERTZ CAR RENTAL") < rows.index("SOUTHWES")
    for hidden in ("Sample ACH payment", "Test membership fee", "Combine points", "Points adjustment"):
        assert hidden not in rows
    assert "Chase Ultimate Rewards" in default and "United MileagePlus" in default
    assert "Issuer-reported miles</p><strong>788.52</strong>" in default
    assert "Issuer-reported points</p><strong>719.75</strong>" in default
    assert "1,508.27" not in default
    metrics = re.findall(r'<section class="pf-metrics".*?</section>', default, re.DOTALL)
    for kind in ("account", "all"):
        markup = browser.get(f"{base}&kind={kind}").get_data(as_text=True)
        assert "Points adjustment" in markup and "Combine points" in markup
        assert all(block in markup for block in metrics)
        assert ("Sample ACH payment" in markup) == (kind == "all")
    filtered = browser.get(
        f"{base}&owner={united_owner}&card={united}&program=united-mileageplus&kind=purchase&status=transaction_confirmed",
    ).get_data(as_text=True)
    assert len(re.findall(r'<tr role="row">', filtered)) == 5  # Four data rows plus the header.
    assert 'id="summary-united-mileageplus"' in filtered and 'id="summary-chase-ur"' not in filtered
    assert b"No activity matches" in browser.get(f"{base}&kind=account&status=transaction_confirmed").data
    assert b"No activity matches" in browser.get(f"{base}&owner={united_owner}&card={preferred}").data


def test_household_activity_pagination_keeps_every_filter_and_summary(app, ledger):
    browser, token, household, card = ledger
    with app.app_context():
        owner = db.session.get(HouseholdCard, card).owner_id
    purchases = [f"1234,11/18/2026,11/19/2026,Page merchant {i},General,Sale,-10.00," for i in range(43)]
    import_csv(browser, token, card, extra_activity(*purchases))
    filters = dict(household=household, card=card, owner=owner, program="chase-ur", kind="purchase",
                   status="calculated_only")
    url = "/perkfolio?" + "&".join(f"{key}={value}" for key, value in filters.items())
    first = browser.get(url).get_data(as_text=True)
    next_url = unescape(re.search(r'href="([^"]+)">Next →</a>', first)[1])
    assert parse_qs(urlsplit(next_url).query) == {**{key: [str(value)] for key, value in filters.items()}, "page": ["2"]}
    second = browser.get(next_url).get_data(as_text=True)
    assert second.count("<summary><span>Page merchant") == 3
    assert "Expected points</p><strong>430.00</strong>" in first and "Expected points</p><strong>430.00</strong>" in second
    assert first.index("Page merchant 42") < first.index("Page merchant 41")
    assert "Page merchant 2</span>" in second
    form = re.search(r'<form[^>]+aria-label="Filter household activity">.*?</form>', second, re.DOTALL)[0]
    assert 'name="page"' not in form


def test_activity_select_count_independent_of_row_count(app, ledger):
    browser, token, household, card = ledger
    with app.app_context():
        engine = db.engine
    statements = []

    def record_query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    counts = []
    for size in (2, 22):
        records = [f"1234,11/18/2026,11/19/2026,Query merchant {size}-{i},General,Sale,-10.00," for i in range(size)]
        import_csv(browser, token, card, extra_activity(*records))
        event.listen(engine, "before_cursor_execute", record_query)
        try:
            assert browser.get(f"/perkfolio?household={household}").status_code == 200
            counts.append(len(statements))
            statements.clear()
        finally:
            event.remove(engine, "before_cursor_execute", record_query)
    assert counts[0] == counts[1]


def test_csv_confirmation_requires_its_own_signed_preview(app, ledger):
    browser, token, household, first = ledger
    second = added_card(catalog_card(app, browser, token, household, "chase-ink-business-unlimited", "1234"))
    first_url = preview(browser, token, first).location
    second_url = preview(browser, token, second).location
    page = browser.get(first_url)
    signature = re.search(rb'name="candidates" value="([a-f0-9]+)"', page.data)[1].decode()
    payload = dict(csrf_token=token, action="confirm", rows=[2], candidates=signature)
    assert browser.post(first_url, data=payload).status_code == 400
    assert browser.post(second_url, data=dict(payload, preview_token=reward_preview_token(page))).status_code == 400
    with app.app_context():
        assert CardTransaction.query.count() == 0
    assert confirm(browser, token, first_url).status_code == 302
    assert confirm(browser, token, second_url).status_code == 302


@pytest.mark.parametrize("filename,result,digits", [
    ("Chase1234_Activity.csv", "canonical_match", "1234"),
    ("Chase1234_Activity_20261208.csv", "canonical_match", "1234"),
    ("Chase1234_Activity20240702_20260702_20260702.CSV", "canonical_match", "1234"),
    ("chase1234_activity.csv", "canonical_match", "1234"),
    ("Chase1234 - Activity 20261208.CSV", "canonical_match", "1234"),
    ("Chase1234-Activity-2026-12-01_2026-12-08.csv", "canonical_match", "1234"),
    (r"C:\fakepath\Chase1234_Activity.csv", "canonical_match", "1234"),
    ("Chase9639_Activity.csv", "canonical_mismatch", "9639"),
    ("Chase9639_Activity_20261208.csv", "canonical_mismatch", "9639"),
    ("activity.csv", "noncanonical", None),
    ("chase_activity.csv", "noncanonical", None),
    ("export_1234.csv", "noncanonical", None),
    ("transactions_20261208.csv", "noncanonical", None),
    ("Chase_1234_Activity.csv", "noncanonical", None),
    ("Chase12345_Activity.csv", "noncanonical", None),
    ("Chase1234_Activity_9639.csv", "noncanonical", None),
    ("Chasé1234_Activity.csv", "noncanonical", None),
    ("Other_9639/Chase1234_Activity.csv", "canonical_match", "1234"),
])
def test_chase_filename_classification(filename, result, digits):
    assert parse_filename(filename, "1234") == (result, digits)


def test_single_card_csv_fixture_is_verified_and_imported(app, ledger):
    browser, token, household, card = ledger
    other_card = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567"))
    name = "Chase1234_Activity_20261208.CSV"
    prepared = preview(browser, token, card, SINGLE_CARD, name)
    assert prepared.status_code == 302
    page = browser.get(prepared.location)
    assert b"Card verified from Chase filename." in page.data
    assert b'name="confirm_selected_card"' not in page.data
    assert confirm(browser, token, prepared.location).status_code == 302

    with app.app_context():
        batch = ImportBatch.query.one()
        assert (batch.state, batch.mapping_version, batch.imported_count, batch.preview) == (
            "confirmed", "chase-activity-v3", 4, None,
        )
        rows = CardTransaction.query.order_by(CardTransaction.source_row).all()
        assert len(rows) == 4
        assert all(row.card_id == card and row.kind == "purchase" and row.source_type == "Sale" for row in rows)
        assert [row.transaction_date.isoformat() for row in rows] == [
            "2026-12-06", "2026-12-04", "2026-11-28", "2026-11-27",
        ]
        assert [row.post_date.isoformat() for row in rows] == [
            "2026-12-07", "2026-12-06", "2026-11-29", "2026-11-29",
        ]
        amounts = [Decimal("69.14"), Decimal("19.77"), Decimal("42.90"), Decimal("35.38")]
        assert [row.eligible_spend for row in rows] == amounts
        assert [row.original_amount for row in rows] == [-amount for amount in amounts]
        assert [row.merchant for row in rows] == [
            "BM JIN 28NAPERVILLE", "CHIPOTLE MEX GR ONLINE", "LOVE S 0876 OUTSIDE", "DOMINO S 2909",
        ]
        assert [row.issuer_category for row in rows] == ["Food & Drink", "Food & Drink", "Gas", "Food & Drink"]

    repeated = preview(browser, token, card, SINGLE_CARD, name)
    assert repeated.location.endswith(f"card={card}")
    wrong_card = preview(browser, token, other_card, SINGLE_CARD, name)
    assert wrong_card.status_code == 400
    assert b"ending in 1234" in wrong_card.data and b"ending in 4567" in wrong_card.data
    pending = preview(browser, token, other_card, SINGLE_CARD, "Chase4567_Activity.csv")
    assert confirm(browser, token, pending.location).status_code == 302
    with app.app_context():
        assert CardTransaction.query.count() == 8
        assert len({row.fingerprint for row in CardTransaction.query}) == 4
        assert len({batch.file_hash for batch in ImportBatch.query}) == 1
        assert {row.calculation.program_id for row in CardTransaction.query} == {program.id for program in RewardProgram.query}


def test_chase_headers_support_bom_arbitrary_order_and_optional_memo():
    line = "12/6/2026,12/7/2026,Sample Shop,Food & Drink,Sale,-69.14"
    header = "Transaction Date,Post Date,Description,Category,Type,Amount"
    baseline = parse_activity(f"{header}\n{line}\n".encode(), "1234", "Chase1234_Activity.csv")[1]
    reordered = ("\ufeffMemo,Type,Amount,Category,Post Date,Description,Transaction Date,Card\n"
                 "Private memo,Sale,-69.14,Food & Drink,12/7/2026,Sample Shop,12/6/2026,1234\n").encode()
    _, rows, verification = parse_activity(reordered, "1234", "transactions_20261208.csv")
    assert verification == "csv_card_column" and rows == baseline
    assert "Private memo" not in repr(rows)


@pytest.mark.parametrize("data,message", [
    (SINGLE_CARD.replace(b"Memo", b"Amount", 1), "duplicate headers"),
    (SINGLE_CARD.replace(b",Category", b"", 1), "with transaction date"),
    (SINGLE_CARD.replace(b"Memo", b"Extra", 1), "unexpected headers"),
    (SINGLE_CARD.replace(b"-69.14,", b"-69.14", 1), "columns does not match"),
    (SINGLE_CARD.replace(b"-69.14,", b"-69.14,,", 1), "columns does not match"),
    (SINGLE_CARD.replace(b"BM * JIN 28NAPERVILLE", b'"Unclosed', 1), "well-formed UTF-8"),
    (ACTIVITY.replace(b"1234,", b"4321,", 1), "Card field must match"),
    (ACTIVITY.replace(b"1234,", b"4321,"), "Card field must match"),
])
def test_bad_chase_csv_shape_and_card_values(data, message):
    with pytest.raises(InputError, match=message):
        parse_activity(data, "1234", "Chase1234_Activity.csv")


def test_chase_csv_limits_remain_in_effect():
    header, row, *_ = SINGLE_CARD.splitlines(keepends=True)
    assert len(parse_activity(header + row * MAX_ROWS, "1234")[1]) == MAX_ROWS
    with pytest.raises(InputError, match="2,000|2000"):
        parse_activity(header + row * (MAX_ROWS + 1), "1234")
    with pytest.raises(InputError, match="512 KB"):
        parse_activity(b" " * (MAX_BYTES + 1), "1234")


def test_chase_row_and_filename_checks_both_apply(app, ledger):
    browser, token, _, card = ledger
    for suffix in ("", "_20261208"):
        for data in (ACTIVITY, SINGLE_CARD):
            mismatched = preview(browser, token, card, data, f"Chase9639_Activity{suffix}.csv")
            assert mismatched.status_code == 400
            assert "ending in 9639, but you selected the card ending in 1234" in mismatched.get_data(as_text=True)
    invalid_row = preview(browser, token, card, ACTIVITY.replace(b"1234,", b"9639,", 1), "Chase1234_Activity.csv")
    assert invalid_row.status_code == 400
    assert b"Card field must match" in invalid_row.data
    with app.app_context():
        assert ImportBatch.query.count() == 0

    for filename in ("Chase1234_Activity.csv", "transactions_20261208.csv"):
        response = preview(browser, token, card, ACTIVITY, filename)
        assert b"Card verified from CSV rows." in browser.get(response.location).data
    assert confirm(browser, token, response.location).status_code == 302


@pytest.mark.parametrize("filename", [
    "export_1234.csv", "Chasé1234_Activity.csv", "Chasé9639_Activity.csv",
])
def test_noncanonical_single_card_requires_explicit_confirmation(app, ledger, filename):
    browser, token, _, card = ledger
    response = preview(browser, token, card, SINGLE_CARD, filename)
    page = browser.get(response.location)
    assert b"filename does not identify a Chase card" in page.data
    assert b"ending in 1234, owned by Owner 1" in page.data
    assert b"I confirm this single-card Chase export belongs to this card." in page.data
    rejected = confirm(browser, token, response.location)
    assert rejected.status_code == 400
    assert b"Confirm that this single-card Chase export belongs to the selected card." in rejected.data
    assert b"DOMINO" in rejected.data and b"Review import" in rejected.data
    with app.app_context():
        batch = ImportBatch.query.one()
        assert batch.preview["verification"] == "selected_card_confirmation"
        assert batch.preview["source_filename"] == filename
        assert batch.state == "preview_v2" and CardTransaction.query.count() == 0
    assert confirm(browser, token, response.location, confirm_card=True).status_code == 302


def test_normalized_duplicates_span_both_chase_formats(app, ledger):
    browser, token, _, card = ledger
    header, *rows = SINGLE_CARD.splitlines(keepends=True)
    with_card = b"Card," + header + b"".join(b"1234," + row for row in rows)
    import_csv(browser, token, card, with_card)
    response = preview(browser, token, card, SINGLE_CARD, "Chase1234_Activity.csv")
    page = browser.get(response.location)
    assert b"4 duplicate candidates" in page.data
    assert b"Same normalized transaction exists" in page.data
    assert confirm(browser, token, response.location).status_code == 400
    with app.app_context():
        assert CardTransaction.query.count() == 4


def test_reexport_of_confirmed_v2_ticket_is_a_duplicate_without_rewriting_it(app, ledger):
    browser, token, _, card = ledger
    description = "UNITED 0167429900240"
    activity = extra_activity(f"1234,12/06/2026,12/07/2026,{description},Travel,Sale,-10.00,")
    import_csv(browser, token, card, activity)
    legacy_key = fingerprint("2026-12-06", "2026-12-07", description, "purchase", "-10.00", None)
    with app.app_context():
        ImportBatch.query.one().mapping_version = "chase-activity-v2"
        transaction = CardTransaction.query.one()
        transaction.description = transaction.merchant = description
        transaction.fingerprint = legacy_key
        db.session.commit()

    repeated = preview(browser, token, card, activity.replace(b"UNITED 016", b"United  016 "))
    page = browser.get(repeated.location)
    assert b"1 duplicate candidates" in page.data and b"Same normalized transaction exists" in page.data
    assert b"UNITED TICKET XXXXXXXXX0240" in page.data and description.encode() not in page.data
    assert confirm(browser, token, repeated.location).status_code == 400
    with app.app_context():
        transaction = CardTransaction.query.one()
        assert transaction.description == transaction.merchant == description
        assert transaction.fingerprint == legacy_key
        batch = ImportBatch.query.filter_by(state="confirmed").one()
        assert batch.mapping_version == "chase-activity-v2" and batch.imported_count == 1


def test_import_error_recovers_card_context_without_batch(app, ledger):
    browser, token, household, card = ledger
    invalid = preview(browser, token, card, SINGLE_CARD, "Chase9639_Activity.csv")
    markup = invalid.get_data(as_text=True)
    assert invalid.status_code == 400
    for text in ("Import transactions", "Chase Ink Business Preferred", "Owner 1", "ending in 1234",
                 "Try another file", "Return to card activity", "Match rewards", "Card rules", "Manage card"):
        assert text in markup
    for url in (f"/perkfolio?household={household}&amp;card={card}", f"/perkfolio/cards/{card}/edit",
                f"/perkfolio/cards/{card}/rules", f"/perkfolio/cards/{card}/reconcile"):
        assert url in markup

    too_big = preview(browser, token, card, b"x" * (MAX_BYTES + 32 * 1024), "activity.csv")
    assert too_big.status_code == 413 and b"Try another file" in too_big.data and b"512 KB" in too_big.data
    with app.app_context():
        assert ImportBatch.query.count() == 0
    outsider, outsider_token = login(app, user=2)
    assert preview(outsider, outsider_token, card, SINGLE_CARD).status_code == 404
    assert preview(browser, "wrong", card, SINGLE_CARD).status_code == 403


def test_expired_and_old_version_previews_link_to_reupload(app, ledger):
    browser, token, _, card = ledger
    old = preview(browser, token, card, ACTIVITY)
    with app.app_context():
        batch = ImportBatch.query.one()
        batch.mapping_version = "chase-activity-v1"
        batch.state = "preview"
        batch.preview = batch.preview["rows"]
        db.session.commit()
    result = browser.get(old.location)
    assert result.status_code == 410 and b"This preview is no longer available" in result.data
    live = preview(browser, token, card, ACTIVITY)
    with app.app_context():
        batch = ImportBatch.query.order_by(ImportBatch.id.desc()).first()
        batch.created_at = batch.created_at.replace(year=2000)
        db.session.commit()
    result = browser.get(live.location)
    assert result.status_code == 410 and b"Try another file" in result.data


def test_pending_v2_preview_cannot_be_confirmed(app, ledger):
    browser, token, _, card = ledger
    path = preview(browser, token, card, ACTIVITY).location
    page = browser.get(path)
    signature = re.search(rb'name="candidates" value="([a-f0-9]+)"', page.data)[1].decode()
    payload = dict(csrf_token=token, action="confirm", rows=[2], candidates=signature,
                   preview_token=reward_preview_token(page))
    with app.app_context():
        ImportBatch.query.one().mapping_version = "chase-activity-v2"
        db.session.commit()

    for result in (browser.get(path), browser.post(path, data=payload)):
        assert result.status_code == 410 and b"Upload the file again" in result.data
    with app.app_context():
        assert CardTransaction.query.count() == 0
    import_csv(browser, token, card, ACTIVITY)
    with app.app_context():
        assert ImportBatch.query.filter_by(state="confirmed").one().mapping_version == "chase-activity-v3"


def add_second_owner(app, browser, token, household):
    response = browser.post(f"/perkfolio/households/{household}", data=dict(
        csrf_token=token, action="member", name="Other cardholder",
    ))
    assert response.status_code == 302
    with app.app_context():
        return HouseholdMember.query.filter_by(household_id=household, name="Other cardholder").one().id


def edit_details(browser, token, card, **fields):
    payload = dict(csrf_token=token, owner=1, last_four="1234", opened_on="2020-01-01", closing_day=25, due_day=21)
    payload.update(fields)
    return browser.post(f"/perkfolio/cards/{card}/edit", data=payload)


def test_manage_cards_and_contextual_actions_survive_empty_activity(app, ledger):
    browser, token, household, card = ledger
    owner = add_second_owner(app, browser, token, household)
    other = added_card(catalog_card(app, browser, token, household, INK_PREFERRED, "5678", owner,
                                   balance="200.25", balance_as_of="2026-12-08"))
    united = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567"))
    assert preview(browser, token, card, SINGLE_CARD, "Chase9639_Activity.csv").status_code == 400
    import_csv(browser, token, other, ACTIVITY.replace(b"1234,", b"5678,"))
    submit_evidence(browser, token, united, "2026-12-08,Miles adjustment,adjustment,,15.00,")

    page = browser.get(f"/perkfolio/cards?household={household}")
    assert page.status_code == 200 and page.headers["Cache-Control"] == "private, no-store"
    markup = page.get_data(as_text=True)
    for identifier, suffix in [(card, "1234"), (other, "5678"), (united, "4567")]:
        article = re.search(rf'<article[^>]+aria-labelledby="card-{identifier}".*?</article>', markup, re.DOTALL)[0]
        assert suffix in article
        for action in ("import", "reconcile", "rules", "edit"):
            assert f'/perkfolio/cards/{identifier}/{action}' in article
        assert f"card={identifier}" in article
        assert ("Other cardholder" in article) == (identifier == other)
        assert ("200.25 points" in article) == (identifier == other)
        assert ("Confirmed · 33 rows" in article) == (identifier == other)
        assert "Chase activity CSV" in article and "Chase Rewards Activity text" in article
        assert ("United MileagePlus (miles)" in article) == (identifier == united)
    for fragment in ("Manage cards", "Add a card", "Household settings"):
        assert fragment in browser.get(f"/perkfolio?household={household}").get_data(as_text=True)
    for identifier in (card, united):
        focused = browser.get(f"/perkfolio?household={household}&card={identifier}&kind=fee").get_data(as_text=True)
        assert "No activity matches these filters." in focused
        for label in ("Import transactions", "Match rewards", "Card rules", "Edit card", "Back to all household activity"):
            assert label in focused
    outsider, unauthorized_token = login(app, user=2)
    assert outsider.get(f"/perkfolio/cards?household={household}").status_code == 404
    assert outsider.get(f"/perkfolio/cards/{card}/edit").status_code == 404
    assert edit_details(outsider, unauthorized_token, card).status_code == 404
    assert edit_details(browser, "", card).status_code == 403


def test_edit_card_preserves_legacy_ledger_and_invalidates_old_suffix_preview(app, ledger):
    browser, token, household, card = ledger
    new_owner = add_second_owner(app, browser, token, household)
    import_csv(browser, token, card)
    submit_evidence(browser, token, card)
    pending = preview(browser, token, card, SINGLE_CARD, "Chase1234_Activity.csv").location

    def snapshot():
        models = (ImportBatch, CardTransaction, RewardCalculation, RewardComponent, ObservedReward, RewardMatch, ReviewItem)
        return {model: [tuple(getattr(row, column.name) for column in model.__table__.columns)
                        for row in model.query.order_by(model.id)] for model in models}

    with app.app_context():
        ImportBatch.query.filter_by(card_id=card, state="confirmed").one().mapping_version = "chase-activity-v1"
        db.session.commit()
        before = snapshot()
        account = db.session.get(HouseholdCard, card).reward_account_id
        product = db.session.get(HouseholdCard, card).product_id
        assert len(before[CardTransaction]) == 33 and len(before[ObservedReward]) == 8 and len(before[RewardMatch]) == 7

    edit_url = f"/perkfolio/cards/{card}/edit"
    edit_page = browser.get(edit_url)
    assert b'confirm_last_four' in edit_page.data and b'Welcome' in edit_page.data.title()
    fields = dict(owner=new_owner, last_four="9876", opened_on="2021-01-02", closing_day=19, due_day=16,
                  product_started_on="2022-03-04", reward_enrolled_on="2022-04-05", anniversary_on="2022-07-08",
                  fee_posted_on="2022-08-09", balance="250.70", balance_as_of="2026-12-07",
                  welcome_offer="Synthetic welcome offer", product=9999)
    denied = edit_details(browser, token, card, **fields)
    assert denied.status_code == 400 and b"Confirm the last-four change" in denied.data
    assert b'value="9876"' in denied.data
    with app.app_context():
        assert db.session.get(HouseholdCard, card).last_four == "1234"
        assert snapshot() == before

    assert edit_details(browser, token, card, **fields, confirm_last_four="yes").status_code == 302
    rejected = confirm(browser, token, pending)
    assert rejected.status_code == 400 and b"owner changed. Upload the file again." in rejected.data
    with app.app_context():
        saved = db.session.get(HouseholdCard, card)
        assert (saved.id, saved.product_id, saved.reward_account_id) == (card, product, account)
        assert saved.owner_id == saved.reward_account.owner_id == new_owner
        assert (saved.last_four, saved.closing_day, saved.due_day) == ("9876", 19, 16)
        assert saved.opened_on == date(2021, 1, 2)
        assert saved.product_started_on == date(2022, 3, 4)
        assert saved.reward_enrolled_on == date(2022, 4, 5)
        assert saved.anniversary_on == date(2022, 7, 8)
        assert saved.fee_posted_on == date(2022, 8, 9)
        assert saved.welcome_offer == "Synthetic welcome offer"
        assert saved.reward_account.balance == Decimal("250.70")
        assert saved.reward_account.balance_as_of == date(2026, 12, 7)
        assert snapshot() == before
    assert preview(browser, token, card, SINGLE_CARD, "Chase1234_Activity.csv").status_code == 400
    assert preview(browser, token, card, ACTIVITY, "activity.csv").status_code == 400
    assert preview(browser, token, card, SINGLE_CARD, "Chase9876_Activity.csv").status_code == 302


def test_card_close_day_edit_keeps_imported_statement_cycle_reconcilable(app, ledger):
    browser, token, household, card = ledger
    historical_close = date(2026, 11, 25)
    import_csv(browser, token, card, extra_activity("1234,11/17/2026,11/18/2026,Sample shop,General,Sale,-10.00,"))
    with app.app_context():
        transaction = CardTransaction.query.filter_by(card_id=card).one()
        assert transaction.cycle_close == historical_close
        transaction_id = transaction.id

    assert edit_details(browser, token, card, closing_day=19).status_code == 302
    assert statement(browser, token, card, closing=historical_close.isoformat(), total="10.00").status_code == 302
    assert statement(browser, token, card, closing="2026-11-19", total="0.00").status_code == 302

    other = added_card(catalog_card(app, browser, token, household, INK_PREFERRED, "2345", closing_day=24))
    import_csv(browser, token, other, extra_activity("2345,11/17/2026,11/18/2026,Other shop,General,Sale,-5.00,"))
    assert statement(browser, token, other, closing="2026-11-24", total="5.00").status_code == 302
    rejected = statement(browser, token, card, closing="2026-11-24", total="0.00")
    assert rejected.status_code == 400 and b"Choose a date that is a statement close for this card." in rejected.data

    outsider, outsider_token = login(app, user=2)
    assert statement(outsider, outsider_token, card, total="10.00").status_code == 404
    with app.app_context():
        assert db.session.get(HouseholdCard, card).closing_day == 19
        assert db.session.get(CardTransaction, transaction_id).cycle_close == historical_close
        cycles = {cycle.closing_on: cycle for cycle in ReconciliationCycle.query.filter_by(card_id=card)}
        assert set(cycles) == {historical_close, date(2026, 11, 19)}
        assert cycles[historical_close].status == "statement_reconciled"
        assert next(bucket.expected for bucket in cycles[date(2026, 11, 19)].buckets
                    if bucket.kind == "total") == Decimal("0.00")


def test_card_close_day_edit_keeps_saved_statement_cycle_editable_without_transactions(app, ledger):
    browser, token, _, card = ledger
    assert statement(browser, token, card, total="0.00").status_code == 302
    with app.app_context():
        cycle_id = ReconciliationCycle.query.filter_by(card_id=card).one().id

    assert edit_details(browser, token, card, closing_day=19).status_code == 302
    assert statement(browser, token, card, total="12.50").status_code == 302
    with app.app_context():
        assert CardTransaction.query.filter_by(card_id=card).count() == 0
        cycle = ReconciliationCycle.query.filter_by(card_id=card).one()
        assert cycle.id == cycle_id and cycle.closing_on == date(2026, 11, 25)
        assert next(bucket.observed for bucket in cycle.buckets if bucket.kind == "total") == Decimal("12.50")


def test_edit_without_imports_checks_uniqueness_and_validates_fields(app, ledger):
    browser, token, household, card = ledger
    other = added_card(catalog_card(app, browser, token, household, INK_PREFERRED, "9876"))
    assert b"confirm_last_four" not in browser.get(f"/perkfolio/cards/{other}/edit").data
    result = edit_details(browser, token, card, last_four="9876")
    assert result.status_code == 400 and b"already has this card product" in result.data
    assert edit_details(browser, token, card, owner=9999).status_code == 404
    assert edit_details(browser, token, card, opened_on="2026-02-30").status_code == 400
    assert edit_details(browser, token, card, balance="100.00").status_code == 400
    assert edit_details(browser, token, other, last_four="6789", balance="0", balance_as_of="2026-12-08").status_code == 302
    with app.app_context():
        assert db.session.get(HouseholdCard, card).last_four == "1234"
        saved = db.session.get(HouseholdCard, other)
        assert saved.last_four == "6789" and saved.reward_account.balance == Decimal("0.00")


def test_preview_confirm_rechecks_the_stored_original_filename(app, ledger):
    browser, token, _, card = ledger
    response = preview(browser, token, card, SINGLE_CARD, "Chase1234_Activity.csv")
    path = response.location
    signature = re.search(rb'name="candidates" value="([a-f0-9]+)"', browser.get(path).data)[1].decode()
    with app.app_context():
        batch = ImportBatch.query.one()
        batch.preview = {**batch.preview, "source_filename": "Chase9639_Activity.csv"}
        batch_id, payload_hash = batch.id, fingerprint(batch.preview)
        db.session.commit()
    signer = URLSafeTimedSerializer(app.secret_key, salt=f"perkfolio.csv:1:{card}:{batch_id}")
    confirmed = browser.post(path, data=dict(
        csrf_token=token, action="confirm", rows=[2], candidates=signature,
        preview_token=signer.dumps([signature, payload_hash]), confirm_selected_card="yes",
    ))
    assert confirmed.status_code == 400 and b"ending in 9639" in confirmed.data
    with app.app_context():
        assert CardTransaction.query.count() == 0
