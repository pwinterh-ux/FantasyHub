from collections import Counter
import csv
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import sys
from types import ModuleType

import pytest
from sqlalchemy import event, inspect, text
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from app import create_app, db
from models import User
from perkfolio.importers.chase import MAX_BYTES, parse_activity
from perkfolio.models import (
    CardProduct, CardTransaction, EarningRule, Household, HouseholdCard, HouseholdMember, ImportBatch, ObservedReward,
    ProductVersion, ReconciliationCycle, ReviewItem, RewardMatch, TABLES,
)
from perkfolio.services import reconciliation
from perkfolio.validation import InputError, normalize_merchant
from scripts.migrate_perkfolio import downgrade, migrate

FIXTURES = Path(__file__).with_name("fixtures") / "perkfolio"
ACTIVITY = (FIXTURES / "chase_activity.csv").read_bytes()
EVIDENCE = (FIXTURES / "issuer_evidence.csv").read_text()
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
        product = CardProduct.query.one()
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


def confirm(browser, token, path, *, enabled=False, rows=None):
    page = browser.get(path)
    assert page.status_code == 200
    markup = page.get_data(as_text=True)
    signature = re.search(r'name="candidates" value="([a-f0-9]+)"', markup)[1]
    if rows is None:
        rows = re.findall(r'name="rows" value="([0-9]+)"[^>]* checked', markup)
    return browser.post(path, data=dict(csrf_token=token, action="confirm", rows=rows, candidates=signature,
                                        pre_open="yes" if enabled else ""))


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


def extra_activity(*rows):
    return (CHASE_HEADER + "\n".join(rows) + "\n").encode()


def statement(browser, token, card, **fields):
    payload = dict(csrf_token=token, action="statement", closing="2026-11-25", cause="unexplained", **fields)
    return browser.post(f"/perkfolio/cards/{card}/reconcile", data=payload)


def test_chase_parser_types_amounts_and_merchant_punctuation():
    file_hash, rows = parse_activity(ACTIVITY, "1234")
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
            assert abs(match.date_difference) <= 2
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
    assert b"7 purchases confirmed" in page.data
    assert b"-1,700.00" not in page.data
    page = browser.get(f"/perkfolio/cards/{card}/reconcile")
    assert b"Exact post date" in page.data and b"Date within two days" in page.data
    assert b"Account activity" in page.data and b"-1,700.00" in page.data
    assert browser.get(preview_path).status_code == 302
    with app.app_context():
        batch = ImportBatch.query.one()
        assert batch.confirmed_at and batch.created_at and batch.preview is None
        assert batch.filename == "activity.csv" and batch.file_hash == sha256(ACTIVITY).hexdigest()
        assert batch.mapping_version == "chase-activity-v1"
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
        product = CardProduct.query.one()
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
        assert CardProduct.query.count() == 1
        assert EarningRule.query.count() == 5
        assert User.query.count() == 3
        downgrade()
        tables = inspect(db.engine).get_table_names()
        assert "users" in tables and not any(table.startswith("perkfolio_") for table in tables)
        migrate()
        assert CardProduct.query.count() == 1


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
