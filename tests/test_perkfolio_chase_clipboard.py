from collections import Counter
from datetime import date
from decimal import Decimal
import re

import pytest

from perkfolio.importers.chase_rewards import parse_rewards_clipboard, parse_rewards_text
from perkfolio.models import CardTransaction, ObservedReward, RewardMatch
from perkfolio.validation import InputError

from test_perkfolio import (
    FIXTURES, added_card, app, catalog_card, confirm_rewards, extra_activity, import_csv, ledger, preview,
    preview_rewards, reward_preview_token,
)

PENDING = (FIXTURES / "chase_pending_clipboard.txt").read_text()
TRANSACTIONS = (FIXTURES / "chase_pending_clipboard_transactions.csv").read_bytes()


def summary(name, *, day="Dec 7", earn="1x earn", reward="10.00 pts", amount="$10.00"):
    return f"{name}, {day}, 2026{earn}, {reward}, {amount}"


def details(name, *, day="Dec 7", earn="1x earn", reward="10.00 pts", amount="$10.00"):
    return f"{name}\n{day}, 2026\n{earn}\n{reward}\n{amount}"


@pytest.mark.parametrize("clipboard", [
    "PAPERCRAFT, INC., Dec 7, 20261.5x earn, 15.00 pts, $10.00",
    "PAPERCRAFT, INC., Dec 7, 2026 1.5X EARN, 15.00 pt, $10.00",
    "PAPERCRAFT, INC., Dec 7, 2026, 1.5x earn, 15.00 point, $10.00",
    "PAPERCRAFT, INC. ; Dec 7, 2026 | $10.00,15.00 points • 1.5x earn",
    "PAPERCRAFT, INC.\n December\u00a07,\u20092026\u202f1.5\u00a0× EARN\n15.00 PTS $10.00",
    "PAPERCRAFT, INC.\n\nDec 7, 2026\n1.5x earn\n\n15.00 pt\n$10.00",
    "PAPERCRAFT, INC., Dec 7, 20261.5xearn15.00pts$10.00 Show more transaction details",
])
def test_layout_variants(clipboard):
    row, = parse_rewards_text(clipboard)
    assert row == {
        "activity_date": date(2026, 12, 7),
        "description": "PAPERCRAFT, INC.", "merchant": "PAPERCRAFT INC", "kind": "purchase",
        "amount": Decimal("10.00"), "points": Decimal("15.00"), "multiplier": Decimal("1.5"),
        "unit": "points", "posting_status": "unknown",
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_paired_and_unpaired_layouts(reverse):
    left = [summary("Papercraft Inc."), summary("Northstar"), summary("Separate summary", day="Dec 5")]
    right = [details("Separate details", day="Dec 6"), details("NORTHSTAR"), details("PAPERCRAFT, INC.")]
    records = right + left if reverse else left + right
    clipboard = parse_rewards_clipboard("\n".join(["Current & pending activity", *records]))
    assert clipboard.representations == 6
    assert Counter(row["description"] for row in clipboard.rows) == {
        "PAPERCRAFT, INC.": 1, "NORTHSTAR": 1, "Separate summary": 1, "Separate details": 1,
    }
    assert {row["posting_status"] for row in clipboard.rows} == {"pending"}


def test_identical_occurrences_and_masking_collisions():
    first, second = "UNITED 0169900024101", "UNITED 0169900034101"
    raw = [summary(first), details(first), summary(second), details(second)]
    clipboard = parse_rewards_clipboard("\n".join(raw))
    assert clipboard.representations == 4
    assert len(clipboard.rows) == 2 and clipboard.rows[0] == clipboard.rows[1]
    assert all(row["description"] == "UNITED TICKET XXXXXXXXX4101" for row in clipboard.rows)
    assert len(parse_rewards_text("\n".join([summary(first), details(second)]))) == 2
    assert len(parse_rewards_text("\n".join([summary(first)] * 2))) == 2
    assert len(parse_rewards_text("\n".join([details(first)] * 2))) == 2
    assert len(parse_rewards_text("\n".join(raw[:2] * 2))) == 2
    assert len(parse_rewards_text("\n".join([summary(first), details("UNITED TICKET XXXXXXXXX4101")]))) == 1


@pytest.mark.parametrize("records", [
    [summary("Shop"), summary("Shop"), details("Shop")],
    [details("Shop"), summary("Shop"), details("Shop")],
    [summary("Shop"), summary("Shop"), details("Shop"), details("Shop")],
    [summary("UNITED 0169900024101"), summary("UNITED 0169900034101"), details("UNITED TICKET XXXXXXXXX4101")],
])
def test_ambiguous_pairing_blocks_preview(records):
    with pytest.raises(InputError, match="Ambiguous summary/detail pairing") as raised:
        parse_rewards_text("\n".join(records))
    assert "0169900024101" not in str(raised.value) and "0169900034101" not in str(raised.value)


@pytest.mark.parametrize(("changes", "field"), [
    ({"amount": "$9.00"}, "dollar amount"),
    ({"reward": "9.00 pts"}, "rewards amount"),
    ({"reward": "10.00 miles"}, "rewards currency"),
    ({"earn": "1.5x earn"}, "earning multiplier"),
    ({"day": "Dec 6"}, "activity date"),
    ({"reward": "-10.00 pts"}, "activity type"),
])
def test_conflicting_representations(changes, field):
    ticket = "UNITED 0169900024101"
    with pytest.raises(InputError, match=rf"Conflicting summary and expanded details.*{field}") as raised:
        parse_rewards_text(f"{summary(ticket)}\n{details(ticket, **changes)}")
    assert "line 1" in str(raised.value) and "near line 2" in str(raised.value)
    assert "UNITED TICKET XXXXXXXXX4101" in str(raised.value) and ticket not in str(raised.value)


def test_status_sections_are_scoped_and_repeatable():
    clipboard = parse_rewards_clipboard(f"""Current & pending activity
{summary("Shop")}
Posted activity
{details("Shop")}
Posted activity
{summary("Another Store")}
{details("Another Store")}
Current & pending activity
{summary("Third shop")}
""")
    assert clipboard.representations == 5
    assert [row["posting_status"] for row in clipboard.rows] == ["pending", "posted", "posted", "pending"]


def test_account_activity_and_refund_variants():
    rows = parse_rewards_text("""Posted activity
Transfer points to partners, Dec 5, 2026, Redemption, −24,000 pts
Transfer points to partners
Dec 5, 2026 Redemption -24,000 pts
Partner redemption | Nov 30, 2026 | -257,000 points
Combine points, Dec 5, 2026, +143,223 pt
Combine points
Dec 6, 2026 -143,223 points
Welcome points bonus, Dec 7, 2026, 10,000 points
Promotional bonus
Dec 7, 2026
1,000 points
Adjustment to points, Dec 7, 2026, -12.50 points
Retailer, Dec 7, 2026, 1x earn, −15.15 pt, $−15.15
""")
    assert [row["kind"] for row in rows] == [
        "partner_transfer", "redemption", "transfer", "transfer", "welcome_bonus",
        "promotion_bonus", "adjustment", "refund",
    ]
    assert [row["points"] for row in rows] == list(map(
        Decimal, ("-24000", "-257000", "143223", "-143223", "10000", "1000", "-12.50", "-15.15"),
    ))
    assert all(row["amount"] is row["multiplier"] is None for row in rows[:-1])
    assert rows[-1]["amount"] == Decimal("15.15")
    assert rows[-1]["multiplier"] == Decimal("1")


@pytest.mark.parametrize(("source", "message"), [
    ("Shop\n10 points\n$10.00", "Missing Chase activity date"),
    ("Shop\nDec 7, 2026\n1x earn\n$10.00", "Missing rewards amount"),
    ("Unexpected loyalty event\nDec 7, 2026\n-10 points", "Include a dollar amount.*recognized activity"),
    ("Shop, Feb 29, 2026, 1x earn, 10 pts, $10.00", "valid date"),
    ("Shop, Dec 7 2026, 10 pts, $10.00", "valid Chase activity date"),
    ("Shop, Dec 7, 2026, -1x earn, 10 pts, $10.00", "valid earning multiplier"),
    ("Shop, Dec 7, 2026, 101x earn, 10 pts, $10.00", "reported multiplier.*between"),
    ("Shop, Dec 7, 2026, 10,00 pts, $10.00", "valid reported points"),
    ("Shop, Dec 7, 2026, 10 pts, $10.00, $11.00", "Conflicting or repeated dollar amount"),
    ("Shop\nDec 7, 2026\n10 pts\n11 pts\n$10.00", "Conflicting or repeated rewards amount"),
    ("Shop\nDec 7, 2026\n9900123\n10 pts\n$10.00", "Unexpected numeric"),
    ("Shop\nDec 7, 2026\n10 pts\n$10.00\nDec 8, 2026", "Ambiguous record boundaries"),
    ("Shop\nDec 7, 2026\n10 pts\n$10.00\nUnrecognized link\n", "Missing Chase activity date"),
    ("Shop\nDec 7, 2026\n10 pts\n$10.00\nAnother Shop\nDec 8, 2026", "Missing rewards amount"),
    ("4111 1111 1111 1111, Dec 7, 2026, 10 pts, $10.00", "full card number"),
    ("(⋯)", "Unsupported format"),
])
def test_malformed_clipboard_has_safe_location(source, message):
    with pytest.raises(InputError, match=message) as raised:
        parse_rewards_text(source)
    assert re.search(r"Chase rewards entry [12]\. lines? [1-6]", str(raised.value))
    assert "4111 1111 1111 1111" not in str(raised.value) and "9900123" not in str(raised.value)


def test_pending_clipboard_matches_csv_and_reimports_idempotently(app, ledger):
    browser, token, household, preferred = ledger
    united = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567"))
    clipboard = parse_rewards_clipboard(PENDING)
    assert clipboard.representations == 30
    assert len(clipboard.rows) == 15
    assert {row["kind"] for row in clipboard.rows} == {"purchase"}
    assert {row["posting_status"] for row in clipboard.rows} == {"pending"}
    assert sum(row["amount"] for row in clipboard.rows) == Decimal("838.92")
    assert sum(row["points"] for row in clipboard.rows) == Decimal("973.32")
    assert len({row["merchant"] for row in clipboard.rows if row["merchant"].startswith("UNITED TICKET")}) == 12
    import_csv(browser, token, united, TRANSACTIONS)

    mismatch = preview_rewards(browser, token, preferred, PENDING)
    assert mismatch.status_code == 400 and b"Chase Ultimate Rewards accepts points" in mismatch.data
    assert b"PAPERCRAFT, INC." in mismatch.data and "lines 3–7".encode() in mismatch.data
    rejected = preview_rewards(browser, token, united, PENDING + "Incomplete shop\nDec 7, 2026")
    assert rejected.status_code == 400 and b"Missing rewards amount" in rejected.data
    assert b'name="preview_token"' not in rejected.data
    with app.app_context():
        assert ObservedReward.query.count() == RewardMatch.query.count() == 0

    page = preview_rewards(browser, token, united, PENDING)
    signed = reward_preview_token(page)
    assert b"30 clipboard representations recognized" in page.data
    assert b"15 summary/detail" in page.data
    assert b"15 issuer activity observations ready for review" in page.data
    assert page.data.count(b"Exact match") == page.data.count(b"Pending") == page.data.count(b">0.00</td>") == 15
    assert not re.search(rb"016[0-9]{10}", page.data)
    with app.app_context():
        assert ObservedReward.query.count() == RewardMatch.query.count() == 0

    result = confirm_rewards(browser, token, united, signed, follow_redirects=True)
    assert b"Added 15" in result.data
    replay = confirm_rewards(browser, token, united, signed)
    assert replay.status_code == 409 and b"30 clipboard representations" in replay.data
    assert replay.data.count(b"Duplicate already imported") == 15
    assert b"Added 0" in confirm_rewards(
        browser, token, united, reward_preview_token(preview_rewards(browser, token, united, PENDING)),
        follow_redirects=True,
    ).data
    repeated_csv = preview(browser, token, united, TRANSACTIONS)
    assert repeated_csv.status_code == 302 and repeated_csv.location.startswith("/perkfolio?")
    with app.app_context():
        transactions = CardTransaction.query.filter_by(card_id=united).all()
        observations = ObservedReward.query.filter_by(card_id=united).all()
        assert len(transactions) == len(observations) == RewardMatch.query.count() == 15
        assert sum(transaction.eligible_spend for transaction in transactions) == Decimal("838.92")
        assert sum(observation.points for observation in observations) == Decimal("973.32")
        assert all(row.posting_status == "pending" and row.amount == row.match.transaction.eligible_spend
                   and row.points == row.match.transaction.calculation.total for row in observations)


def test_same_mask_tickets_keep_ambiguous_match_review(app, ledger):
    browser, token, household, _ = ledger
    united = added_card(catalog_card(app, browser, token, household, "chase-united-explorer", "4567"))
    tickets = ("UNITED 0169900024101", "UNITED 0169900034101")
    import_csv(browser, token, united, extra_activity(*(
        f"4567,11/30/2026,12/01/2026,{ticket},Travel,Sale,-5.60," for ticket in tickets
    )))
    records = []
    for ticket in tickets:
        fields = dict(day="Nov 30", earn="3x earn", reward="16.80 miles", amount="$5.60")
        records.extend([summary(ticket, **fields), details(ticket, **fields)])
    source = "\n".join(["Current & pending activity", *records])
    page = preview_rewards(browser, token, united, source)
    assert page.data.count(b"Ambiguous exact match") == 2
    assert page.data.count(b"Exact match") == 0
    with app.app_context():
        transactions = CardTransaction.query.filter_by(card_id=united).order_by(CardTransaction.id).all()
        choices = {f"match_{index}": str(row.id) for index, row in enumerate(transactions, 1)}
    result = confirm_rewards(browser, token, united, reward_preview_token(page), **choices)
    assert result.status_code == 302
    repeated = preview_rewards(browser, token, united, source)
    assert repeated.data.count(b"Duplicate already imported") == 2
    assert confirm_rewards(browser, token, united, reward_preview_token(repeated)).status_code == 302
    with app.app_context():
        observations = ObservedReward.query.filter_by(card_id=united).all()
        assert {row.occurrence for row in observations} == {1, 2}
        assert {row.description for row in observations} == {"UNITED TICKET XXXXXXXXX4101"}
        assert {row.match.method for row in observations} == {"manual"}
