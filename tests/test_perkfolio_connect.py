"""Synthetic issuer observations, including the CSV and paste entry points."""
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import re
from uuid import uuid4

import pytest
from sqlalchemy import event

from app import db
from perkfolio.importers.connect import MAX_BYTES, parse_capture
from perkfolio.models import (CardTransaction, HouseholdCard, ImportBatch, ObservedReward, RewardBalance,
                             RewardCalculation, RewardMatch, ReviewItem)
from perkfolio.services import connect_import, reward_accounts
from perkfolio.services.overview import current_balances
from perkfolio.validation import InputError
from test_perkfolio import (added_card, app, catalog_card, create_card, extra_activity, import_csv, ledger, login,
                            preview_rewards, confirm_rewards, reward_preview_token)

FIXTURE = Path(__file__).parent / "fixtures/perkfolio/connect_household.json"


def capture(*, financial=True, rewards=True):
    data = json.loads(FIXTURE.read_text())
    card, *rest = data["cards"]
    data["cards"] = [card]
    for key in ("account_snapshot", "earnings_summary"):
        card.pop(key)
    if not financial:
        card.pop("financial_capture")
    if not rewards:
        card.pop("activity_capture")
    return data


def reset_rows(ds, rows):
    ds["records"] = rows
    ds["record_count"] = len(rows)
    if "loaded_count" in ds:
        ds["loaded_count"] = ds["available_count"] = len(rows)
    days = [row["transaction_date"] for row in rows]
    ds["oldest_date"] = min(days, default=None)
    ds["newest_date"] = max(days, default=None)


class Importer:
    def __init__(self, app, ledger):
        self.app = app
        self.client, self.token, self.hh, self.card = ledger
        self.url = f"/perkfolio/households/{self.hh}/connect"

    def upload(self, data):
        return self.client.post(self.url, data=dict(csrf_token=self.token, capture=(BytesIO(json.dumps(data).encode()), "synthetic.json")))

    def prepare(self, data):
        response = self.upload(data)
        assert response.status_code == 302, response.get_data(as_text=True)
        return self.signature(response.location)

    def signature(self, path):
        page = self.client.get(path)
        assert page.status_code == 200, page.get_data(as_text=True)
        return path, re.search(r'name="signature" type="hidden" value="([a-f0-9]+)"', page.get_data(as_text=True))[1]

    def post(self, path, sig, ack=True):
        return self.client.post(path, data=dict(action="confirm", csrf_token=self.token, signature=sig, acknowledge="yes" if ack else ""))

    def receipt(self, path):
        return self.client.get(path + "?format=json").get_json()

    def run(self, data):
        path, sig = self.prepare(data)
        result = self.post(path, sig)
        assert result.status_code == 302, result.get_data(as_text=True)
        return self.receipt(path)["cards"][0]


@pytest.fixture
def importer(app, ledger):
    return Importer(app, ledger)


def test_read_only_preview_repeat_confirmation_and_changed_uuids(app, importer):
    data = capture()
    path, sig = importer.prepare(data)
    with app.app_context():
        assert not any(m.query.count() for m in (CardTransaction, ObservedReward, RewardMatch, RewardBalance, RewardCalculation))
    assert importer.post(path, sig).status_code == 302
    first = importer.receipt(path)
    assert importer.post(path, sig).status_code == 302 and importer.receipt(path) == first
    assert first["cards"][0]["matches"] == 1
    assert importer.run(data)["counts"]["unchanged"] == 3
    for d in ("financial_capture", "activity_capture"):
        for r in data["cards"][0][d]["records"]:
            r["record_id"] = str(uuid4())
    assert importer.run(data)["counts"]["unchanged"] == 3
    with app.app_context():
        assert (CardTransaction.query.count(), ObservedReward.query.count(), RewardMatch.query.count()) == (2, 1, 1)
        txn = RewardMatch.query.one().transaction
        assert txn.post_date is txn.cycle_close is txn.source_type is None


def test_overlap_partial_and_rolling_rewards_preserve_history(app, importer):
    data = capture()
    importer.run(data)
    with app.app_context():
        match = RewardMatch.query.one()
        original = match.id, match.evidence_id, match.transaction_id, match.matched_at
    card = data["cards"][0]
    reset_rows(card["activity_capture"], [])
    fc = card["financial_capture"]
    row = fc["records"][-1]
    reset_rows(fc, [row, dict(row, transaction_date="2026-12-02")])
    counts = importer.run(data)["counts"]
    assert counts["new"] == counts["unchanged"] == 1
    with app.app_context():
        m = RewardMatch.query.one()
        assert (m.id, m.evidence_id, m.transaction_id, m.matched_at) == original
        assert CardTransaction.query.count() == 3 and ObservedReward.query.one().points == 10


def test_existing_csv_preserved_and_connect_enriched_by_csv(app, importer):
    raw = extra_activity("1234,11/20/2026,11/21/2026,Synthetic Market,Travel,Sale,-10.00,")
    import_csv(importer.client, importer.token, importer.card, raw)
    data = capture(rewards=False)
    fc = data["cards"][0]["financial_capture"]
    for r in fc["records"]:
        r["issuer_category"] = None
    assert importer.run(data)["counts"]["unchanged"] == 1
    second = extra_activity("1234,12/01/2026,12/03/2026,Synthetic Market,Shopping,Sale,-10.00,")
    import_csv(importer.client, importer.token, importer.card, second)
    with app.app_context():
        a, b = CardTransaction.query.order_by(CardTransaction.transaction_date).all()
        assert (str(a.post_date), a.source_type, a.issuer_category) == ("2026-11-21", "Sale", "Travel")
        assert (str(b.post_date), b.source_type, b.issuer_category) == ("2026-12-03", "Sale", "Shopping")
    assert importer.run(data)["counts"]["unchanged"] == 2


def test_rewards_only_legacy_reuses_paste_and_preserves_nulls(app, importer):
    page = preview_rewards(importer.client, importer.token, importer.card,
                           "Posted activity\nSynthetic Market\nNov 20, 2026\n1x earn\n10 pts\n$10.00")
    assert confirm_rewards(importer.client, importer.token, importer.card, reward_preview_token(page)).status_code == 302
    data = capture(financial=False)
    data["schema_version"] = "1.0"
    row = data["cards"][0]["activity_capture"]["records"][0]
    row["earn_rate"] = None
    assert importer.run(data)["counts"]["unchanged"] == 1
    row["total_rewards"] = None
    assert importer.run(data)["counts"]["rejected"] == 1
    with app.app_context():
        r = ObservedReward.query.one()
        assert (r.points, r.multiplier) == (10, 1)


def test_pending_transition_and_older_conflict(app, importer):
    data = capture(financial=False)
    ds = data["cards"][0]["activity_capture"]
    row = ds["records"][0]
    row["activity_group"] = "Current & Pending Activity"
    importer.run(data)
    row["activity_group"] = "Posted activity"
    ds["captured_at"] = "2026-10-01T12:00:00Z"
    assert importer.run(data)["counts"]["ambiguous"] == 1
    ds["captured_at"] = "2026-12-09T12:00:00Z"
    assert importer.run(data)["counts"]["updated"] == 1
    with app.app_context():
        assert ObservedReward.query.one().posting_status == "posted"


def test_airline_occurrences_and_untrusted_proposal(app, importer):
    data = capture()
    card = data["cards"][0]
    fc = card["financial_capture"]
    r = dict(fc["records"][0], description="United Airlines")
    reset_rows(fc, [dict(r, record_id=str(uuid4())) for _ in range(12)])
    rew = card["activity_capture"]["records"][0]
    rew["description"] = r["description"]
    card["proposed_matches"] = dict(matched=[dict(reward_record_id=rew["record_id"], financial_record_id=fc["records"][0]["record_id"],
                                                 method="unique_date_amount_merchant")], potential=[], unmatched_reward_record_ids=[],
                                    financial_purchases_outside_reward_dates=0, unmatched_financial_purchases=11, non_purchase_rewards=0)
    assert importer.run(data)["counts"]["ambiguous_matches"] == 1
    assert importer.run(data)["counts"]["unchanged"] == 13
    with app.app_context():
        assert CardTransaction.query.count() == 12 and RewardMatch.query.count() == 0
        assert ReviewItem.query.filter_by(cause="ambiguous_match").count() > 0


def test_stale_preview_rechecks_state_and_membership(app, importer):
    path, sig = importer.prepare(capture())
    importer.run(capture())
    assert importer.post(path, sig).status_code == 409
    foreign, token = login(app, 2)
    assert foreign.post(path, data=dict(csrf_token=token, action="confirm", signature=sig)).status_code in (400, 404)
    assert importer.post(*importer.signature(path)).status_code == 302


def test_manual_mapping_and_contradictory_identity(app, importer):
    data = capture()
    identity = data["cards"][0]["card_identity"]
    identity["last_four"] = None
    page = importer.upload(data)
    assert b"Map captured cards" in importer.client.get(page.location).data
    key = "card_" + data["cards"][0]["card_id"]
    assert importer.client.post(page.location, data={"csrf_token":importer.token, "action":"map",key:99999}).status_code == 400
    assert importer.client.post(page.location, data={"csrf_token":importer.token, "action":"map",key:importer.card}).status_code == 302
    assert importer.post(*importer.signature(page.location)).status_code == 302
    assert importer.receipt(page.location)["cards"][0]["attribution"] == "manual"
    identity["perkfolio_card_id"] = importer.card
    assert importer.run(data)["attribution"] == "automatic"
    identity["reward_program"] = "united_mileageplus"
    assert importer.upload(data).status_code == 400


def test_multicard_mixed_rewards_balances_and_isolation(app, importer):
    data = json.loads(FIXTURE.read_text())
    for product, ending in [("chase-ink-business-unlimited","2345"), ("chase-sapphire-preferred","3456"), ("chase-united-explorer","4567")]:
        cid = added_card(catalog_card(app, importer.client, importer.token, importer.hh, product, ending))
        if ending == "2345":
            with app.app_context():
                first = db.session.get(HouseholdCard, importer.card)
                reward_accounts.share_account(db.session.get(HouseholdCard,cid), first.reward_account, 1)
                db.session.commit()
    other, token = login(app, 2)
    _, isolated = create_card(app, other, token, owner=2)
    path, sig = importer.prepare(data)
    assert importer.post(path, sig).status_code == 302
    receipt = importer.receipt(path)
    assert len(receipt["cards"]) == 4
    programs = {row["unit"]: row for row in receipt["program_balances"]}
    assert programs["points"]["accounts"] == 2 and programs["miles"]["accounts"] == 1
    assert all(Decimal(row["projected"]) == 0 for row in programs.values())
    with app.app_context():
        assert ObservedReward.query.count() == 8 and CardTransaction.query.count() == 18
        assert CardTransaction.query.filter_by(card_id=isolated).count() == 0
        assert RewardBalance.query.count() == 6
        assert all(b.balance == 0 for b in RewardBalance.query.filter_by(scope="available"))
        assert all(b.balance == 5 for b in RewardBalance.query.filter_by(scope="pending"))
        c = db.session.get(HouseholdCard, importer.card)
        assert current_balances([c],date(2026,12,8))[c.id].amount == 0
        assert ObservedReward.query.filter(ObservedReward.kind.in_(["partner_transfer","transfer"])).count() == 2
        mile = ObservedReward.query.join(HouseholdCard, HouseholdCard.id == ObservedReward.card_id).filter(HouseholdCard.last_four=="4567").one()
        assert db.session.get(HouseholdCard,mile.card_id).product.program.unit == "miles"
    data["cards"][0]["card_identity"]["perkfolio_card_id"] = isolated
    assert importer.upload(data).status_code == 400


def test_summary_only_has_no_synthetic_movements(app, importer):
    data = json.loads(FIXTURE.read_text())
    card = data["cards"][0]
    data["cards"] = [card]
    del card["activity_capture"], card["financial_capture"]
    card["redemption_summary"] = deepcopy(card["earnings_summary"])
    receipt = importer.run(data)
    assert set(receipt["datasets"]) == {"account_snapshot","earnings_summary","redemption_summary"}
    with app.app_context():
        assert CardTransaction.query.count() == ObservedReward.query.count() == 0
        assert ImportBatch.query.one().preview["card_evidence"]["summaries"]["redemption_summary"]["total_rewards"] == "240"


def test_gap_acknowledgement_partial_filtered_and_inactive_bridge(importer):
    data = capture(rewards=False)
    fc = data["cards"][0]["financial_capture"]
    row = fc["records"][0]
    reset_rows(fc,[dict(row,transaction_date="2026-11-15")])
    fc["selected_range"] = dict(start="2026-11-01",end="2026-11-15",unfiltered=True)
    initial = importer.run(data)
    assert initial["coverage"]["rewards"]["status"] == "unobserved"
    del fc["selected_range"]
    reset_rows(fc,[dict(row,transaction_date="2026-11-20")])
    path,sig = importer.prepare(data)
    assert importer.post(path,sig,False).status_code == 400
    assert importer.post(path,sig).status_code == 302
    gap = [["2026-11-16","2026-11-19"]]
    assert importer.receipt(path)["cards"][0]["coverage"]["financial"]["gaps"] == gap
    reset_rows(fc,[])
    fc["selected_range"] = dict(start="2026-11-16",end="2026-11-19",unfiltered=False)
    assert importer.run(data)["coverage"]["financial"]["gaps"] == gap
    fc["selected_range"]["unfiltered"] = True
    assert importer.run(data)["coverage"]["financial"]["gaps"] == []


def test_eleven_months_unchanged_skips_calculation_and_batches_lookup(app, importer, monkeypatch):
    data = capture(rewards=False)
    fc = data["cards"][0]["financial_capture"]
    row = fc["records"][0]
    reset_rows(fc, [dict(row,transaction_date=str(date(2026,1,1)+timedelta(days=i))) for i in range(334)])
    importer.run(data)
    def unexpected(*a,**k):
        pytest.fail("unchanged transactions must skip calculation")
    monkeypatch.setattr(connect_import,"calculate",unexpected)
    statements = []
    with app.app_context():
        engine = db.engine
    def collect(conn,cursor,statement,*args):
        if "perkfolio_transactions" in statement:
            statements.append(statement)
    event.listen(engine,"before_cursor_execute",collect)
    try:
        assert importer.run(data)["counts"]["unchanged"] == 334
    finally:
        event.remove(engine,"before_cursor_execute",collect)
    assert len(statements) < 12
    assert not any(s.startswith(("UPDATE","INSERT","DELETE")) for s in statements)


@pytest.mark.parametrize("field,value", [("original_amount","10.00"),("displayed_amount","10.001"),
                                         ("post_date","2026-01-01"),("original_amount","123456789123.00")])
def test_invalid_financial_rows_are_identified(importer,field,value):
    data = capture(rewards=False)
    data["cards"][0]["financial_capture"]["records"][0][field] = value
    assert importer.run(data)["counts"]["rejected"] == 1


@pytest.mark.parametrize("field,value", [("transaction_date","2026-02-30"),("currency","EUR"),("original_amount",10.0)])
def test_invalid_schema_blocks_preview(importer,field,value):
    data = capture(rewards=False)
    data["cards"][0]["financial_capture"]["records"][0][field] = value
    assert importer.upload(data).status_code == 400


def test_bounded_payload_and_duplicate_fields():
    for raw in [b"x"*(MAX_BYTES+1),b'{"cards":[],"cards":[]}']:
        with pytest.raises(InputError):
            parse_capture(raw)


def test_old_summary_and_active_reward_windows_are_observations(importer):
    data = capture(financial=False)
    card = data["cards"][0]
    prior = deepcopy(card["activity_capture"])
    prior["captured_at"] = "2026-11-21T12:00:00Z"
    card["previous_activity_captures"] = [prior]
    stats = importer.run(data)["counts"]
    assert stats["new"] == stats["unchanged"] == 1


def test_issuer_amount_correction_is_scoped_to_unmatched_connect_evidence(app, importer):
    data = capture(rewards=False)
    fc = data["cards"][0]["financial_capture"]
    row = fc["records"][0]
    reset_rows(fc, [row])
    row["issuer_transaction_id"] = "synthetic-issuer-reference"
    importer.run(data)
    row.update(original_amount="-12.50", displayed_amount="12.50")
    assert importer.run(data)["counts"]["updated"] == 1
    with app.app_context():
        txn = CardTransaction.query.one()
        assert txn.original_amount == Decimal("-12.50") and txn.eligible_spend == Decimal("12.50")
    row["description"] = "Different merchant"
    assert importer.run(data)["counts"]["ambiguous"] == 1


def add_reference(row):
    detail = {key: row[key] for key in (
        "description", "transaction_date", "amount", "total_rewards", "reward_unit", "earn_rate", "activity_type")}
    row["detail"] = dict(detail, captured_at="2026-12-08T17:00:00Z", page_type="transaction_detail",
                         capture_source="live_dom", parser_version="synthetic", issuer_description=None,
                         transaction_type=None, post_date=None, components=[], order_reference="demo-order",
                         issuer_status=None, source_last_four=None, destination_last_four=None,
                         transfer_direction=None, partner_program=None)


@pytest.mark.parametrize("matched", [True, False])
def test_referenced_reward_correction_requires_review_for_confirmed_match(app, importer, matched):
    data = capture(financial=matched)
    row = data["cards"][0]["activity_capture"]["records"][0]
    add_reference(row)
    importer.run(data)
    row["detail"]["total_rewards"] = row["total_rewards"] = "20.00"
    data["cards"][0]["activity_capture"]["captured_at"] = "2026-12-09T17:00:00Z"
    counts = importer.run(data)["counts"]
    with app.app_context():
        r = ObservedReward.query.one()
        if matched:
            assert counts["ambiguous"] == 1 and r.points == 10 and r.match
        else:
            assert counts["updated"] == 1 and r.points == 20


def test_concurrent_confirmation_returns_one_receipt(app, importer):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path, sig = importer.prepare(capture())
    barrier = Barrier(2)
    def submit():
        with app.app_context():
            barrier.wait(timeout=5)
            return connect_import.confirm(importer.hh, 1, int(path.rsplit("/", 1)[-1]), sig)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(submit) for _ in range(2)]
        first, second = (result.result(timeout=15) for result in results)
    assert first == second
    with app.app_context():
        assert ImportBatch.query.filter_by(state="confirmed").count() == 1
        assert CardTransaction.query.count() == 2 and ObservedReward.query.count() == 1


def test_atomic_failure_on_second_card_rolls_back_first_and_can_retry(app, importer, monkeypatch):
    data = json.loads(FIXTURE.read_text())
    data["cards"] = data["cards"][:2]
    added_card(catalog_card(app, importer.client, importer.token, importer.hh, "chase-ink-business-unlimited","2345"))
    path, sig = importer.prepare(data)
    original = connect_import.apply_card
    def fail(card, *args):
        if card.last_four == "2345":
            raise InputError("Synthetic failure.")
        return original(card, *args)
    with monkeypatch.context() as patch:
        patch.setattr(connect_import, "apply_card", fail)
        assert importer.post(path,sig).status_code == 400
    with app.app_context():
        assert not any(m.query.count() for m in (CardTransaction, RewardCalculation, ObservedReward, RewardMatch, RewardBalance))
        assert ImportBatch.query.one().state == connect_import.DRAFT
    assert importer.post(path,sig).status_code == 302


def test_filtered_rewards_and_later_owner_attestation(importer, app):
    data = capture(financial=False)
    ds = data["cards"][0]["activity_capture"]
    ds.update(completeness="filtered_history", activity_filter="Purchases")
    ds["selected_range"] = {"start":"2026-11-01","end":"2026-11-20","unfiltered":False}
    assert importer.run(data)["coverage"]["rewards"]["verified"] == []
    del ds["selected_range"]
    reset_rows(ds,[dict(ds["records"][0],transaction_date="2026-12-01")])
    assert importer.run(data)["coverage"]["rewards"]["gaps"] == [["2026-11-21","2026-11-30"]]
    with app.app_context():
        account = db.session.get(HouseholdCard, importer.card).reward_account
        reward_accounts.attest_coverage(account, date(2026,11,21), date(2026,11,30), "available", 1)
        db.session.commit()
    assert importer.run(data)["coverage"]["rewards"]["gaps"] == []


def test_unit_mismatch_and_conflicting_aliases_do_not_mutate_other_card(importer):
    data = capture()
    card = data["cards"][0]
    card["activity_capture"]["records"][0]["reward_unit"] = "miles"
    assert importer.run(data)["counts"]["rejected"] == 1
    data["cards"].append(dict(card, card_id=str(uuid4())))
    assert importer.upload(data).status_code == 400


def test_newer_snapshot_remains_current_after_older_capture(app, importer):
    data = json.loads(FIXTURE.read_text())
    card = data["cards"][0]
    data["cards"] = [card]
    importer.run(data)
    card["account_snapshot"].update(captured_at="2026-11-01T12:00:00Z", available_rewards="9000")
    importer.run(data)
    with app.app_context():
        c = db.session.get(HouseholdCard, importer.card)
        assert current_balances([c], date(2026,12,8))[c.id].amount == 0
        assert RewardBalance.query.filter_by(scope="available").count() == 2


def test_expired_preview_and_modified_payload_are_rejected(app, importer):
    path, sig = importer.prepare(capture())
    with app.app_context():
        batch = ImportBatch.query.one()
        batch.preview = dict(batch.preview,digest="changed")
        db.session.commit()
    assert importer.post(path,sig).status_code == 400
    path,sig = importer.prepare(capture())
    with app.app_context():
        batch = db.session.get(ImportBatch,int(path.rsplit("/",1)[-1]))
        batch.created_at -= timedelta(hours=2)
        db.session.commit()
    assert importer.post(path,sig).status_code == 400


def test_populated_sqlite_upgrade_preserves_keys_and_dependents(tmp_path):
    from sqlalchemy import create_engine, inspect
    from scripts.perkfolio_nullable import migrate_optional_fields

    engine = create_engine(f"sqlite:///{tmp_path / 'old.sqlite'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.exec_driver_sql("""CREATE TABLE perkfolio_transactions (
            id INTEGER PRIMARY KEY,
            post_date DATE NOT NULL,
            cycle_close DATE NOT NULL,
            source_type VARCHAR(60) NOT NULL,
            fingerprint VARCHAR(64) UNIQUE)""")
        conn.exec_driver_sql("""CREATE TABLE perkfolio_reward_matches (
            id INTEGER PRIMARY KEY,
            transaction_id INTEGER UNIQUE REFERENCES perkfolio_transactions(id) ON DELETE CASCADE,
            post_date_difference INTEGER NOT NULL)""")
        conn.exec_driver_sql("CREATE INDEX lookup_date ON perkfolio_transactions(post_date)")
        conn.exec_driver_sql("INSERT INTO perkfolio_transactions VALUES (22,'2026-11-01','2026-11-25','Sale','abc')")
        conn.exec_driver_sql("INSERT INTO perkfolio_reward_matches VALUES (56,22,-1)")
    migrate_optional_fields(engine)
    migrate_optional_fields(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT * FROM perkfolio_reward_matches").one() == (56,22,-1)
        assert conn.exec_driver_sql("SELECT source_type FROM perkfolio_transactions").one() == ("Sale",)
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert any(idx["name"] == "lookup_date" for idx in inspect(conn).get_indexes("perkfolio_transactions"))
        conn.exec_driver_sql("INSERT INTO perkfolio_transactions (id) VALUES (23)")
        conn.exec_driver_sql("INSERT INTO perkfolio_reward_matches VALUES (57,23,NULL)")


def test_nullable_posting_through_activity_spending_statement_and_csv(app, importer):
    from perkfolio.services import activity, overview

    data = capture()
    source = data["cards"][0]["financial_capture"]
    purchase = source["records"][0]
    rows = [
        dict(purchase, transaction_date="2026-11-26", description="Later purchase"),
        purchase,
        dict(purchase, kind="payment", description="Automatic payment", transaction_date="2026-11-22",
             original_amount="15.00", displayed_amount="-15.00", issuer_category=None),
    ]
    reset_rows(source, rows)
    importer.run(data)

    def statement(query):
        response = importer.client.get(f"/perkfolio/api/cards/{importer.card}/statement-validation?{query}")
        assert response.status_code == 200
        return response.get_json()

    with app.app_context():
        card = db.session.get(HouseholdCard, importer.card)
        portfolio = overview.build([card], date(2026, 11, 30))
        assert portfolio.spending == 20 and portfolio.purchases == 2
        assert portfolio.earnings[0].reported == 10 and portfolio.earnings[0].expected == 30
        ledger_rows, _ = activity.household_activity([card], "purchase", "")
        assert [r.date.day for r in ledger_rows] == [26, 20]
        assert [r.record.eligible_spend for r in ledger_rows] == [10, 10]
        payments, _ = activity.household_activity([card], "payment", "")
        assert payments[0].record.eligible_spend == payments[0].record.calculation.total == 0
        matched = RewardMatch.query.one()
        before = matched.transaction_id, matched.evidence_id, matched.id
        # Account activity attestations and posted-date transaction selection are independent.
        reward_accounts.attest_coverage(card.reward_account, date(2026,11,1), date(2026,11,30), "posted", 1)
        db.session.commit()
    for query in ("closing_on=2026-11-25", "start=2026-11-01&end=2026-11-25"):
        result = statement(query)
        assert Decimal(result["expected"]) == 0 and result["matched_count"] == 0
        assert before[0] in result["unassigned_posting_ids"] and result["transaction_import_dates"] is None
    assert statement("start=2026-11-01&end=2026-11-25")["coverage_gaps"] == []
    raw = extra_activity("1234,11/20/2026,11/23/2026,Synthetic Market,Travel,Sale,-10.00,")
    import_csv(importer.client, importer.token, importer.card, raw)
    result = statement("closing_on=2026-11-25")
    assert result["matched_count"] == 1 and Decimal(result["expected"]) == 30
    assert result["transaction_import_dates"] == ["2026-11-23", "2026-11-23"]
    assert before[0] not in result["unassigned_posting_ids"]
    assert statement("start=2026-11-19&end=2026-11-22")["matched_count"] == 0
    importer.run(data)
    with app.app_context():
        matched = RewardMatch.query.one()
        assert (matched.transaction_id, matched.evidence_id, matched.id) == before
        assert matched.post_date_difference == -3
        assert (matched.transaction.post_date, matched.transaction.cycle_close) == (date(2026,11,23), date(2026,11,25))


def test_csv_preserves_previously_assigned_cycle_after_closing_day_change(app, importer):
    data = capture(rewards=False)
    ds = data["cards"][0]["financial_capture"]
    reset_rows(ds, [dict(ds["records"][0], post_date="2026-11-21")])
    importer.run(data)
    with app.app_context():
        txn_id = CardTransaction.query.one().id
        assert CardTransaction.query.one().cycle_close == date(2026,11,25)
        db.session.get(HouseholdCard, importer.card).closing_day = 10
        db.session.commit()
    raw = extra_activity("1234,11/20/2026,11/21/2026,Synthetic Market,Shopping,Sale,-10.00,")
    import_csv(importer.client, importer.token, importer.card, raw)
    ds["records"][0].update(post_date=None, issuer_category=None)
    importer.run(data)
    with app.app_context():
        txn = CardTransaction.query.one()
        assert (txn.id, txn.post_date, txn.cycle_close, txn.issuer_category, txn.source_type) == (
            txn_id, date(2026,11,21), date(2026,11,25), "Shopping", "Sale")


def test_paste_reuses_connect_with_missing_multiplier(app, importer):
    data = capture(financial=False)
    data["cards"][0]["activity_capture"]["records"][0]["earn_rate"] = None
    importer.run(data)
    page = preview_rewards(importer.client, importer.token, importer.card,
                           "Posted activity\nSynthetic Market\nNov 20, 2026\n1x earn\n10 pts\n$10.00")
    assert confirm_rewards(importer.client, importer.token, importer.card, reward_preview_token(page)).status_code == 302
    with app.app_context():
        assert ObservedReward.query.one().points == 10


def test_conflicting_shared_balance_defers_only_disputed_scope(app, importer):
    data = json.loads(FIXTURE.read_text())
    data["cards"] = data["cards"][:2]
    second = added_card(catalog_card(app, importer.client, importer.token, importer.hh, "chase-ink-business-unlimited", "2345"))
    with app.app_context():
        first = db.session.get(HouseholdCard, importer.card)
        reward_accounts.share_account(db.session.get(HouseholdCard, second), first.reward_account, 1)
        db.session.commit()
    data["cards"][1]["account_snapshot"]["available_rewards"] = "4.00"
    receipt = importer.run(data)
    assert receipt["counts"]["ambiguous"] == 1
    with app.app_context():
        assert RewardBalance.query.one().scope == "pending"
        assert CardTransaction.query.count() == 4


def paired_capture(financial_names, reward_names, amounts=None):
    data = capture()
    card = data["cards"][0]
    fc, rc = card["financial_capture"], card["activity_capture"]
    for ds, names in ((fc, financial_names), (rc, reward_names)):
        rows = []
        for i, name in enumerate(names):
            amount = amounts[i] if amounts else "5.60"
            row = dict(ds["records"][0], description=name, record_id=str(uuid4()))
            if ds is fc:
                row.update(displayed_amount=amount, original_amount="-" + amount)
            else:
                row.update(amount=amount, total_rewards="16.80", earn_rate="3")
            rows.append(row)
        reset_rows(ds, rows)
    return data


@pytest.mark.parametrize("financial,reward", [
    ("Shutterfly", "SHUTTERFLY, INC."), ("ChatGPT", "OPENAI *CHATGPT SUBSCR"),
    ("Chipotle Mexican Grill", "CHIPOTLE MEX GR ONLINE"),
    ("Murmann Dental Health", "Murmann Dental Health Cent"),
    ("Comcast", "COMCAST / XFINITY"), ("United Ticket XXXXX4321", "UNITED ••••4321"),
])
def test_cross_source_names_and_changed_capture_identity(importer, financial, reward):
    data = paired_capture([financial], [reward])
    assert importer.run(data)["matches"] == 1
    for ds in ("financial_capture", "activity_capture"):
        row = data["cards"][0][ds]["records"][0]
        row.update(description=reward if ds == "financial_capture" else financial, record_id=str(uuid4()))
    assert importer.run(data)["counts"]["unchanged"] == 2


def test_sequence_requires_anchors_and_reciprocal_amount(importer):
    data = paired_capture(["Independent Shop"], ["Different Vendor"])
    assert importer.run(data)["matches"] == 0
    data = paired_capture(["First Cafe", "Independent Shop", "Last Studio"],
                          ["First Cafe", "Different Vendor", "Last Studio"], ["7.00", "5.60", "8.00"])
    card = data["cards"][0]
    fc, rc = card["financial_capture"], card["activity_capture"]
    payment = dict(fc["records"][0], original_amount="100", displayed_amount="-100", kind="payment",
                   description="Payment", record_id=str(uuid4()))
    reset_rows(fc, [fc["records"][0], payment, *fc["records"][1:]])
    bonus = dict(rc["records"][0], description="Promotion", activity_type="bonus", amount=None, earn_rate=None,
                 record_id=str(uuid4()))
    reset_rows(rc, [rc["records"][0], bonus, *rc["records"][1:]])
    assert importer.run(data)["matches"] == 3
    with importer.app.app_context():
        assert RewardMatch.query.filter_by(method="sequence_anchors").count() == 1
    rc["records"].reverse()
    assert importer.run(data)["counts"]["unchanged"] == 8


@pytest.mark.parametrize("variant,expected", [("equal",12), ("tickets",12), ("different_points",0),
                                               ("different_components",0), ("mixed_status",0)])
def test_airline_assignment_and_occurrence_identity(importer, variant, expected):
    names = ["United Airlines"] * 12
    rewards = names.copy()
    if variant == "tickets":
        names = [f"United Ticket XXXXX{i:04}" for i in range(12)]
        rewards = [f"UNITED ••••{i:04}" for i in range(12)]
    data = paired_capture(names, rewards)
    rc = data["cards"][0]["activity_capture"]
    row = rc["records"][0]
    if variant == "different_points":
        row["total_rewards"] = "11.20"
    if variant == "different_components":
        add_reference(row)
        row["detail"].update(order_reference=None, components=[dict(label="Bonus", description=None, rewards="5.60")])
    if variant == "mixed_status":
        row["activity_group"] = "Current & Pending Activity"
    rc["records"].reverse()
    first = importer.run(data)
    assert first["matches"] == expected
    assert importer.run(data)["counts"]["unchanged"] == 24
    with importer.app.app_context():
        assert CardTransaction.query.count() == ObservedReward.query.count() == 12
        assert RewardMatch.query.count() == expected


def test_issue_59_mixed_occurrences_then_all_posted_preserve_links(importer):
    data = paired_capture(["United Airlines"] * 2, ["United Airlines"] * 2)
    rows = data["cards"][0]["activity_capture"]["records"]
    rows[0]["activity_group"] = "Current & Pending Activity"
    assert importer.run(data)["counts"]["new"] == 4
    rows.reverse()
    assert importer.run(data)["counts"]["unchanged"] == 4
    with importer.app.app_context():
        observed = ObservedReward.query.order_by(ObservedReward.occurrence).all()
        assert {r.posting_status for r in observed} == {"pending", "posted"}
        from perkfolio.services.reconciliation import manual_match
        for reward, txn in zip(observed, CardTransaction.query.order_by(CardTransaction.id), strict=True):
            manual_match(reward, txn, 1, "Synthetic receipt")
        db.session.commit()
        original = [(m.evidence_id, m.transaction_id) for m in RewardMatch.query.order_by(RewardMatch.id)]
    for row in rows:
        row["activity_group"] = "Posted activity"
    assert importer.run(data)["counts"]["rewards_updated"] == 1
    assert importer.run(data)["counts"]["unchanged"] == 4
    with importer.app.app_context():
        assert ObservedReward.query.filter_by(posting_status="posted").count() == 2
        assert [(m.evidence_id, m.transaction_id) for m in RewardMatch.query.order_by(RewardMatch.id)] == original


def test_missing_rewards_with_verified_and_uncertain_coverage(importer):
    data = capture()
    ds = data["cards"][0]["financial_capture"]
    rows = ds["records"]
    reset_rows(ds, [*rows, dict(rows[0], transaction_date="2026-01-01")])
    card = importer.run(data)
    assert card["purchase_statuses"] == dict(issuer_matched=1, outside_rewards=1, unexplained_purchase=1)
    assert [item["date"] for item in card["review"] if item["dataset"] == "coverage"] == ["2026-12-01"]
    activity = importer.client.get(f"/perkfolio/activity?household={importer.hh}").data
    assert b"outside available rewards history" in activity and b"Unexplained in-window purchase" in activity


def test_reset_authorization_scope_and_stale_previews(app, importer):
    from models import User
    from perkfolio.models import HouseholdUser, RewardActivityCoverage
    data = capture()
    importer.run(data)
    path, sig = importer.prepare(data)
    paste = preview_rewards(importer.client, importer.token, importer.card,
                            "Posted activity\nOther Shop\nNov 20, 2026\n1x earn\n10 pts\n$10.00")
    paste_token = reward_preview_token(paste)
    foreign, token = login(app, 2)
    other_hh, other_card = create_card(app, foreign, token, owner=2)
    other = Importer(app, (foreign, token, other_hh, other_card))
    other.run(data)
    with app.app_context():
        original = [(m.id, m.transaction_id, m.evidence_id) for m in RewardMatch.query.join(CardTransaction)
                    .filter(CardTransaction.card_id == other_card)]
        db.session.add(HouseholdUser(household_id=importer.hh, user_id=3))
        db.session.commit()
    from test_perkfolio_accounting import api, rule_operation, rule_proposal
    from perkfolio.models import CardEarningRule, RewardCalculationAudit, RewardComponent
    rule_id = rule_proposal(app, importer.card, "category", "travel", start="2026-01-01", end="2026-12-31")
    rule_path = api(importer.card, f"proposals/{rule_id}")
    rule_operation(importer.client, importer.token, rule_path, "approve")
    rule_operation(importer.client, importer.token, rule_path, "apply")
    with app.app_context():
        stable_rule = CardEarningRule.query.one().id
        account_id = db.session.get(HouseholdCard, importer.card).reward_account_id
        db.session.add(RewardActivityCoverage(account_id=account_id, starts_on=date(2026,1,1),
                       ends_on=date(2026,12,1), scope="available"))
        db.session.commit()
        assert RewardCalculationAudit.query.count() > 0
    settings = f"/perkfolio/households/{importer.hh}"
    shared, shared_token = login(app, 3)
    post = dict(action="reset_activity", confirmation="RESET")
    assert shared.post(settings, data=dict(post, csrf_token=shared_token)).status_code == 403
    assert foreign.post(settings, data=dict(post, csrf_token=token)).status_code == 404
    assert importer.client.post(settings, data=post).status_code == 403
    assert importer.client.post(settings, data=dict(post, confirmation="", csrf_token=importer.token)).status_code == 400
    assert importer.client.post(settings, data=dict(post, csrf_token=importer.token)).status_code == 302
    assert importer.post(path, sig).status_code == 400
    assert confirm_rewards(importer.client, importer.token, importer.card, paste_token).status_code == 400
    with app.app_context():
        assert db.session.get(HouseholdCard, importer.card).last_four == "1234"
        assert HouseholdUser.query.filter_by(household_id=importer.hh).count() == 2
        assert User.query.count() == 3
        assert [(m.id,m.transaction_id,m.evidence_id) for m in RewardMatch.query] == original
        assert ImportBatch.query.filter_by(card_id=importer.card).count() == 0
        assert not RewardActivityCoverage.query.count()
        assert not RewardCalculationAudit.query.count()
        assert CardEarningRule.query.one().id == stable_rule
        assert all(component.calculation_id in {r.id for r in RewardCalculation.query} for component in RewardComponent.query)
    assert importer.run(data)["counts"]["new"] == 3
    assert importer.run(data)["counts"]["unchanged"] == 3


def test_reset_failure_rolls_back(app, importer):
    from perkfolio.services.household_reset import reset, generation
    importer.run(capture())
    def interrupt(conn, cursor, stmt, *args):
        if stmt.startswith("DELETE FROM perkfolio_import_batches"):
            raise RuntimeError("synthetic failure")
    with app.app_context():
        engine = db.engine
        event.listen(engine, "before_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError), db.session.begin():
                reset(importer.hh, 1)
        finally:
            event.remove(engine, "before_cursor_execute", interrupt)
        assert generation(importer.hh) == 0
        assert (CardTransaction.query.count(), ObservedReward.query.count(), RewardMatch.query.count()) == (2,1,1)


def test_reset_serializes_with_confirmation(app, importer):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from perkfolio.services.household_reset import reset
    path, sig = importer.prepare(capture())
    barrier = Barrier(2)
    def confirm():
        with app.app_context():
            barrier.wait(timeout=5)
            try:
                connect_import.confirm(importer.hh, 1, int(path.rsplit("/", 1)[-1]), sig)
            except InputError as error:
                assert "unavailable" in str(error)
    def clear():
        with app.app_context(), db.session.begin():
            barrier.wait(timeout=5)
            reset(importer.hh, 1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(f) for f in (confirm, clear)]
        for task in tasks:
            task.result(timeout=15)
    with app.app_context():
        assert not any(model.query.count() for model in (CardTransaction, ObservedReward, ImportBatch, RewardMatch))


def test_reordered_and_extra_unrelated_purchases_remain_unmatched(importer):
    data = paired_capture(["Anchor One", "Store A", "Store B", "Anchor Two"],
                          ["Anchor One", "Unrelated A", "Unrelated B", "Anchor Two"],
                          ["1.00","2.00","2.00","3.00"])
    rc = data["cards"][0]["activity_capture"]
    rows = rc["records"]
    reset_rows(rc, [rows[0],rows[2],rows[1],rows[3]])
    assert importer.run(data)["matches"] == 2


def test_ambiguous_display_changes_defer_both_datasets(importer):
    data = paired_capture(["Synthetic Village Markets"], ["Synthetic Village Markets"])
    importer.run(data)
    for name in ("financial_capture","activity_capture"):
        data["cards"][0][name]["records"][0]["description"] = "Synthetic Village"
    counts = importer.run(data)["counts"]
    assert counts["financial_ambiguous"] == counts["rewards_ambiguous"] == 1
    with importer.app.app_context():
        assert CardTransaction.query.count() == ObservedReward.query.count() == RewardMatch.query.count() == 1


def test_sequence_does_not_bridge_different_posting_groups(importer):
    data = paired_capture(["First", "Local Store", "Last"], ["First", "Issuer Vendor", "Last"],
                          ["1.00", "2.00", "3.00"])
    data["cards"][0]["activity_capture"]["records"][0]["activity_group"] = "Current & Pending Activity"
    assert importer.run(data)["matches"] == 2
