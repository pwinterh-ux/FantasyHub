from datetime import date
from decimal import Decimal
from html import unescape
from pathlib import Path
import re

import pytest
from sqlalchemy import event

from app import db
from perkfolio import routes
from perkfolio.catalog import INK_PREFERRED
from perkfolio.models import HouseholdCard, HouseholdMember, RewardBalance
from perkfolio.services import reward_accounts
from test_perkfolio import added_card, app, catalog_card, create_card, extra_activity, import_csv, ledger, login, submit_evidence


@pytest.fixture(autouse=True)
def december_calendar(monkeypatch):
    class DecemberDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 8)

    monkeypatch.setattr(routes, "date", DecemberDate)


def markup(browser, url):
    response = browser.get(url)
    assert response.status_code == 200
    return response.get_data(as_text=True)


def test_standalone_overview_and_rosterdash_navigation(app):
    browser, _ = login(app)
    overview = markup(browser, "/perkfolio")
    dashboard = markup(browser, "/")
    assert '<body class="pf">' in overview and '<header class="site-header">' not in overview
    assert '<title>Portfolio overview · Perkfolio</title>' in overview
    assert '<h2>Create a household</h2>' in overview
    assert 'href="/">Return to RosterDash' in overview
    assert '<header class="site-header">' in dashboard
    assert 'href="/perkfolio">Perkfolio</a>' in dashboard
    assert "/static/css/perkfolio/" not in dashboard
    assert overview.count("<script ") == overview.count('rel="stylesheet"') == 1

    for fragment in re.findall(r'href="(/perkfolio[^"]*)"', overview):
        assert browser.get(unescape(fragment)).status_code == 200

    templates = Path(__file__).resolve().parents[1] / "templates" / "perkfolio"
    assert all('extends "base.html"' not in template.read_text() for template in templates.glob("*.html"))
    unknown = app.test_client().get("/perkfolio/overview")
    assert unknown.status_code == 302 and "/auth/login?next=" in unknown.location
    app.config["PERKFOLIO_ENABLED"] = False
    assert browser.get("/perkfolio").status_code == 404
    assert 'href="/perkfolio"' not in markup(browser, "/")


def test_household_without_cards(app):
    browser, token = login(app)
    response = browser.post("/perkfolio/households", data=dict(
        csrf_token=token, name="Empty household", member="Owner",
    ), follow_redirects=True)
    assert response.status_code == 200
    assert b"Empty household" in response.data and b"This household has no cards yet." in response.data
    assert b"0 cards" in response.data and b"Balance unavailable" not in response.data


def test_one_card_with_no_balance_or_import_history(app, ledger):
    browser, _, household, _ = ledger
    assert "1 card" in markup(browser, "/perkfolio")
    overview = markup(browser, f"/perkfolio/overview?household={household}")
    assert "Balance unavailable" in overview
    assert "No transactions imported" in overview
    assert "No purchases or refunds imported this month" in overview
    assert "No purchase rewards available" in overview
    with app.app_context():
        assert RewardBalance.query.count() == 0


def test_overview_uses_latest_authorized_balances_and_deduplicates_accounts(app, ledger):
    browser, token, household, original = ledger
    assert browser.post(f"/perkfolio/households/{household}", data=dict(
        csrf_token=token, action="member", name="Jordan",
    )).status_code == 302
    with app.app_context():
        alex = db.session.get(HouseholdCard, original).owner_id
        jordan = HouseholdMember.query.filter_by(name="Jordan").one().id

    primary = added_card(catalog_card(app, browser, token, household, INK_PREFERRED, "8181", alex,
                                     balance="125.50", balance_as_of="2026-11-01"))
    added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567", jordan,
                            balance="77.77", balance_as_of="2026-12-07"))
    added_card(catalog_card(app, browser, token, household, "chase-sapphire-preferred", "2727", jordan))
    with app.app_context():
        account = reward_accounts.account_for_card(db.session.get(HouseholdCard, primary))
        reward_accounts.share_account(db.session.get(HouseholdCard, original), account, 1)
        prior = reward_accounts.record_balance(account, Decimal("150"), date(2026, 12, 4), "posted", 1)
        reward_accounts.record_balance(account, Decimal("130.25"), date(2026, 12, 3), "posted", 1, supersedes=prior)
        db.session.commit()

    response = markup(browser, f"/perkfolio/overview?household={household}")
    assert "4 cards" in response
    assert response.count("Chase Ink Business Preferred</a>") == 2
    assert "<strong>130.25</strong>" in response and "<strong>77.77</strong>" in response
    assert "260.50" not in response and "150.00" not in response and "208.02" not in response
    assert "1 account without a balance" in response and "points" in response
    assert "Dec 3, 2026" in response and "Dec 7, 2026" in response
    assert "130.25 points shared" in response

    filtered = markup(browser, f"/perkfolio/overview?household={household}&owner={jordan}")
    assert "130.25" not in filtered and "Chase Ink Business Preferred" not in filtered
    assert "77.77" in filtered and "Balance unavailable" in filtered
    alex_view = markup(browser, f"/perkfolio/overview?household={household}&owner={alex}")
    assert "United MileagePlus" not in alex_view
    assert "1 account without a balance" not in alex_view

    rewards = markup(browser, f"/perkfolio/rewards?household={household}")
    assert rewards.count(">Record balance</a>") == 3
    destination = f"/perkfolio/cards/{original}/reward-balance"
    fields = dict(balance="400.25", scope="available", observed_on="2026-12-08")
    assert browser.post(destination, data=fields).status_code == 403
    bad = browser.post(destination, data={**fields, "balance": "123.999", "csrf_token": token})
    assert bad.status_code == 400 and b'role="alert"' in bad.data
    saved = browser.post(destination, data={**fields, "csrf_token": token}, follow_redirects=True)
    assert b"Reward balance recorded." in saved.data and b"400.25" in saved.data
    with app.app_context():
        shared_account = reward_accounts.account_for_card(db.session.get(HouseholdCard, original))
        assert reward_accounts.latest_balance(shared_account).balance == Decimal("400.25")


def test_stale_and_zero_are_distinct_from_missing_balance(app, ledger):
    browser, token, household, _ = ledger
    added_card(catalog_card(app, browser, token, household, INK_PREFERRED, "0132",
                            balance="0", balance_as_of="2026-10-01"))
    overview = markup(browser, f"/perkfolio/overview?household={household}")
    assert "<strong>0.00</strong>" in overview
    assert "1 account without a balance" in overview
    assert "1 over 30 days old" in overview


def test_overview_spending_earnings_and_activity_use_imported_records_only(app, ledger):
    browser, token, household, card = ledger
    united = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567"))
    import_csv(browser, token, card, extra_activity(
        "1234,12/06/2026,12/07/2026,Acorn Books,Shopping,Sale,-100.50,",
        "1234,12/08/2026,12/08/2026,Acorn Refund,Shopping,Return,25.25,",
        "1234,12/08/2026,12/08/2026,Payment fixture,,Payment,150.00,",
        "1234,12/08/2026,12/08/2026,Fee fixture,Fees & Adjustments,Fee,-9.00,",
        "1234,11/30/2026,12/01/2026,Prior month purchase,Shopping,Sale,-22.00,",
    ))
    import_csv(browser, token, united, extra_activity(
        "4567,12/07/2026,12/08/2026,UNITED 0160000000001,Travel,Sale,-60.20,",
        "4567,12/06/2026,12/07/2026,Birch Cafe,Food & Drink,Sale,-30.40,",
    ))
    submit_evidence(browser, token, card, """2026-12-07,Acorn Books,purchase,100.50,201.00,2,posted
2026-12-07,No matching transaction,purchase,3.00,999.00,,posted
2026-12-07,Transfer fixture,transfer,,1000.00,,posted
2026-12-07,Bonus fixture,welcome_bonus,,2000.00,,posted
2026-12-07,Redemption fixture,redemption,,-3000.00,,posted""")
    submit_evidence(browser, token, united, "2026-12-08,UNITED 0160000000001,purchase,60.20,120.40,2,pending")

    statements = []
    with app.app_context():
        engine = db.engine

    def record_query(_connection, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record_query)
    try:
        overview = markup(browser, f"/perkfolio/overview?household={household}")
        count = len(statements)
        assert not any(statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for statement in statements)
    finally:
        event.remove(engine, "before_cursor_execute", record_query)

    assert count <= 16
    assert "165.85" in overview and "3 purchases · 1 refund" in overview
    assert "Imported transactions only" in overview and "Latest transaction" in overview
    assert "Issuer-reported" in overview and "201.00 points" in overview
    assert "Expected only" in overview and "-25.25 points" in overview
    assert "Issuer pending" in overview and "120.40 miles" in overview
    assert "60.80 miles" in overview and "1 unmatched reward" in overview
    assert "999.00" not in overview and "2,000.00" not in overview
    recent = overview.split('class="pf-recent-list"')[1].split("</ul>")[0]
    assert recent.index("Acorn Refund") < recent.index("UNITED") < recent.index("Birch Cafe") < recent.index("Acorn Books")
    assert '0160000000001' not in recent and '+$25.25' in recent and '−$100.50' in recent
    for movement in ("Transfer fixture", "Redemption fixture", "Bonus fixture", "Payment fixture", "Fee fixture"):
        assert movement not in overview
    assert "Review 1 unmatched" in markup(browser, f"/perkfolio/imports?household={household}")


def test_overview_and_balance_routes_reject_cross_household_access(app, ledger):
    browser, _, household, card = ledger
    other, other_token = login(app, user=2)
    second, other_card = create_card(app, other, other_token, owner=2, last_four="0753")
    with app.app_context():
        outsider_owner = db.session.get(HouseholdCard, other_card).owner_id

    for endpoint in ("overview", "rewards", "imports"):
        assert other.get(f"/perkfolio/{endpoint}?household={household}").status_code == 404
        assert browser.get(f"/perkfolio/{endpoint}?household={second}").status_code == 404
        assert browser.get(f"/perkfolio/{endpoint}?household={household}&owner={outsider_owner}").status_code == 404
    assert other.get(f"/perkfolio/cards/{card}/reward-balance").status_code == 404
    assert other.post(f"/perkfolio/cards/{card}/reward-balance", data=dict(
        csrf_token=other_token, balance="0", observed_on="2026-12-08", scope="posted",
    )).status_code == 404
    assert browser.get(f"/perkfolio?card={card}").status_code == 200
    assert browser.get(f"/perkfolio/activity?household={household}&card={card}").status_code == 200
