"""Rendered DOM and popup tests against sanitized, reconstructed Chase layouts.
No bank access; browser extension API calls are substituted in popup test.
"""

from pathlib import Path
import json

root = Path(__file__).resolve().parents[1]
header = """<nav-bar><div class="nav-bar"><mds-navigation-bar page-name="Transaction Details"></mds-navigation-bar><div class="card-art-nav-bar"><span class="mds-body-medium">SAMPLE HOLDER (...1234)&nbsp;</span><span>2,400 pts</span></div></div></nav-bar>"""
row = lambda merchant, date, rate, points, amount: (
    f'<li role="listitem"><a href="#"><div><div><span>{merchant}</span><div>{date}</div><div>{rate}</div></div><div><span>{points}</span><span>{amount}</span></div></div></a></li>'
)
rows = row("COMCAST / XFINITY", "Nov 23, 2026", "3x earn", "330 pts", "$110.00") + row(
    "LYFT", "Nov 21, 2026", "5x earn", "399.60 pts", "$79.92"
)
posted = '<div data-list-header-type="read-only" role="presentation"><h2><div><span>Posted activity</span></div></h2></div>'
pending = '<div data-list-header-type="read-only" role="presentation"><h2><div><span>Current &amp; pending activity</span></div></h2></div>'
list_html = (
    header
    + """<div id="octagon-root"><main><form><div><label>Filter by</label><button type="button"><span>All activity</span></button></div></form><ul data-mds-list="true" role="list">"""
    + pending
    + row("DINING", "Dec 6, 2026", "3x earn", "30 pts", "$10.00")
    + posted
    + rows
    + """</ul><p>You've reached the end of your transaction details</p></main></div>"""
)
summary_html = (
    header.replace("Transaction Details", "Rewards Activity")
    + """<main><div><span>SAMPLE HOLDER (...1234)</span><div><div><span>2,400</span></div><div><span>Available points</span></div></div><div><div><span>0</span></div><div><span>Pending points</span><button aria-label="Pending information">?</button></div></div></div><div><div><h2>Your earnings</h2><div>120,000 pts</div><p>Since Jan 2026 statement cycle</p><div><span>1 pt/$1 earned on every purchase</span><span>11,599 pts</span></div><div><span>+2 pts/$1 from 3x categories</span><span>3,504 pts</span></div><div><span>+2 pts on Lyft rides</span><span>1,025 pts</span></div><div><span>Bonus from Shop and Earn</span><span>0 pts</span></div><div><span>Bonus from Refer-A-Business offers</span><span>0 pts</span></div><div><span>Other bonus and rewards activity</span><span>100,000 pts</span></div></div><div><h2>Your redemptions</h2><div>0 pts</div><div>It looks like you haven't redeemed any points recently.</div><div>Learn how to use your points</div></div><div><div>Transaction details</div><ul role="list" data-mds-list="true">"""
    + posted
    + rows
    + """</ul></div></div></main>"""
)
from conftest import module_url as module


def test_rewards_navigation_headers_and_summaries(rendered_page):
    page = rendered_page
    page
    live = module(root / "capture/live.js")
    parser = module(root / "parsers/chase.js")

    def run(html):
        page.set_content(html)
        return page.evaluate(
            """async ([l,p])=>{const {readRenderedRewards}=await import(l);const {parse}=await import(p);const result=readRenderedRewards(location.href,'Chase rewards','capture');return {result,parsed:result&&result.html?parse(result.html,'live_dom'):null}}""",
            [live, parser],
        )

    r = run(list_html)
    print("LIST", json.dumps(r, indent=2))
    i = r["parsed"]["inputs"][0]
    a = i["datasets"]["activity_capture"]
    assert i["identity"]["last_four"] == "1234"
    assert a["record_count"] == 3
    assert [x["activity_group"] for x in a["records"]] == [
        "Current & pending activity",
        "Posted activity",
        "Posted activity",
    ]
    assert a["activity_filter"] == "All activity"
    assert a["completeness"] == "complete_available_history"
    r = run(summary_html)
    print("SUMMARY", json.dumps(r, indent=2))
    d = r["parsed"]["inputs"][0]["datasets"]
    assert d["account_snapshot"]["pending_rewards"] == "0"
    assert d["account_snapshot"]["available_rewards"] == "2400"
    assert d["earnings_summary"]["total_rewards"] == "120000"
    assert len(d["earnings_summary"]["categories"]) == 6
    assert d["redemption_summary"]["total_rewards"] == "0"
    assert d["redemption_summary"]["categories"] == []
    assert "activity_capture" not in d
    # Verify a filtered view is never marked complete and miles stay distinct.
    r = run(list_html.replace("All activity", "Purchases"))
    assert (
        r["parsed"]["inputs"][0]["datasets"]["activity_capture"]["completeness"]
        == "filtered_history"
    )
    r = run(
        list_html.replace("1234", "3456")
        .replace("SAMPLE HOLDER", "United Explorer")
        .replace(" pts", " miles")
    )
    i = r["parsed"]["inputs"][0]
    assert i["identity"]["reward_program"] == "united_mileageplus"
    assert i["identity"]["last_four"] == "3456"
    assert all(
        x["reward_unit"] == "miles"
        for x in i["datasets"]["activity_capture"]["records"]
    )
    r = run(
        list_html.replace("1234", "2345").replace("SAMPLE HOLDER", "Sapphire Preferred")
    )
    assert r["parsed"]["inputs"][0]["identity"]["last_four"] == "2345"
    # A masked merchant identifier must not become a competing card ending.
    r = run(
        list_html.replace("1234", "1234")
        .replace("SAMPLE HOLDER", "Sapphire Preferred")
        .replace("COMCAST / XFINITY", "SAMPLE MERCHANT (...9876)")
    )
    i = r["parsed"]["inputs"][0]
    assert i["identity"]["last_four"] == "1234" and not i["identity"]["ambiguous"], i[
        "identity"
    ]
    print(
        "PASS rendered custom card header, nested group markers, filter, complete history, zero pending, isolated summaries"
    )
