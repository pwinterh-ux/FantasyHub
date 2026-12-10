"""Regression for the actual displayed United markup (synthetic identifiers)."""

from pathlib import Path

root = Path(__file__).resolve().parents[1]
from conftest import module_url as module


def test_nested_united_activity_preserves_twelve_occurrences(rendered_page):
    page = rendered_page

    def run():
        return page.evaluate(
            """async ([l,p])=>{const {readRenderedRewards}=await import(l);const {parse}=await import(p);const r=readRenderedRewards(location.href,'Chase rewards','capture');return {r,p:r?.html?parse(r.html,'live_dom'):null}}""",
            [module(root / "capture/live.js"), module(root / "parsers/chase.js")],
        )

    page.set_content(
        """<h1>Transaction details</h1><main><div>Filter by</div><mds-select></mds-select><mds-list id="pending-activity-list"></mds-list><p>You've reached the end of your transaction details</p></main>"""
    )
    page.evaluate(
        """()=>{document.querySelector('mds-select').attachShadow({mode:'open'}).innerHTML='<button>All activity</button>';const rows=[['SAMPLE INSURANCE COMPANY','Dec 9, 2026','1x earn','410.25 miles','$410.25'],['SAMPLE DENTAL','Dec 8, 2026','1x earn','230 miles','$230.00'],['SAMPLE SHOP','Dec 7, 2026','1x earn','120.75 miles','$120.75'],['SAMPLE RENTAL','Dec 6, 2026','1x earn','240.50 miles','$240.50'],['SAMPLE AIR','Dec 5, 2026','1x earn','30.10 miles','$30.10'],...Array.from({length:12},(_,i)=>['UNITED 016000000'+String(i).padStart(4,'0'),'Nov 30, 2026','3x earn','16.80 miles','$5.60'])];document.querySelector('mds-list').attachShadow({mode:'open'}).innerHTML='<div class="list__container"><div class="list__header">Current &amp; pending activity</div><ul class="list-item list-item__panel">'+rows.map(r=>`<li class="list-item--navigational"><div class="list-item__container"><span class="accessible-text" style="position:absolute;clip:rect(0,0,0,0)">WRONG MERCHANT, Dec 9, 20261x earn, 410.25 miles, $410.25</span><div class="list-item__text-container list-item__text-container--divider" aria-hidden="true"><div class="list-item__text list-item__text--primary"><label class="list-item__label list-item__label--bodyMedium" aria-hidden="true" __skip="true">${r[0]}</label><span class="list-item__description list-item__description--subdued" __skip="true">${r[1]}<br>${r[2]}</span></div><div class="list-item__secondary-container"><div class="list-item__text list-item__text--secondary"><span class="list-item__label list-item__label--regular" __skip="true">${r[3]}</span><span class="list-item__description list-item__description--subdued" __skip="true">${r[4]}</span></div></div></div><a>›</a></div></li>`).join('')+'</ul></div>';}"""
    )
    r = run()
    assert r["p"], r
    a = r["p"]["inputs"][0]["datasets"]["activity_capture"]
    assert a["record_count"] == 17, a
    assert a["records"][0]["description"] == "SAMPLE INSURANCE COMPANY"
    assert a["records"][0]["earn_rate"] == "1"
    assert all(
        x["activity_group"] == "Current & pending activity" for x in a["records"]
    )
    assert a["completeness"] == "complete_available_history"
    from decimal import Decimal

    assert sum(Decimal(x["total_rewards"]) for x in a["records"]) == Decimal("1233.20")
    assert sum(Decimal(x["amount"]) for x in a["records"]) == Decimal("1098.80")
    assert len([x for x in a["records"] if x["amount"] == "5.60"]) == 12
    assert "WRONG MERCHANT" not in r["r"]["html"]
    assert r["r"]["diagnostics"]["transaction_rows_parsed"] == 17
    page.evaluate(
        "document.querySelector('mds-list').shadowRoot.querySelector('label').style.display='none'"
    )
    r = run()
    assert (
        r["r"]["issue"]
        and r["r"]["diagnostics"]["failures"] == [{"row": 1, "field": "merchant"}]
        and r["r"]["diagnostics"]["transaction_rows_parsed"] == 16
        and not r["r"]["html"]
    )
    print(
        "PASS actual nested merchant label, 17 transactions, exact totals, hidden row failure diagnostics"
    )
    page.set_content(
        """<main><h1>Rewards Activity</h1><div><span>United Explorer Card (...1234)</span><div><span>780</span><span>Available miles</span></div><div><span>2,141</span><span>Pending miles</span></div></div><div><div><div><h2>Your earnings</h2><p>0 miles</p><p>Since Jan 2026 statement cycle</p></div></div><div><mds-chart style="display:contents"></mds-chart></div></div><div><h2>Your redemptions</h2><p>0 miles</p><div><span>Pay Yourself Back</span><span>0 miles</span></div></div><div><h2>Transaction details</h2><mds-list></mds-list></div></main>"""
    )
    page.evaluate(
        """()=>{let chart=document.querySelector('mds-chart').attachShadow({mode:'open'});chart.innerHTML='<mds-data-table-for-chart style="display:contents"></mds-data-table-for-chart>';chart.querySelector('mds-data-table-for-chart').attachShadow({mode:'open'}).innerHTML='<table aria-hidden="true"><tbody>'+['+2 additional miles per dollar on United purchases (effective 4/2/26, year-to-date earnings at prior earn rate included)','+1 additional mile per dollar at hotels','+1 additional mile per dollar at restaurants','1 mile per dollar on all purchases','Other miles earned year to date'].map((t,i)=>`<tr class="data-table-for-chart__row data-table-for-chart__row--relaxed data-table-for-chart__row--activated" data-index="${i+1}" data-values="DO NOT READ"><th scope="row" class="data-table-for-chart__row-header"><div class="data-table-for-chart__row-value--text"><span class="data-table-for-chart__swatch-container"><div class="data-table-for-chart__swatch"></div>${t}\n</span></div></th><td class="data-table-for-chart__row-value" style="width:7.3rem"> 0 miles</td></tr>`).join('')+'<tr hidden class="data-table-for-chart__row"><th>HIDDEN</th><td>100 miles</td></tr></tbody></table>';}"""
    )
    r = run()
    assert r["p"], r
    e = r["p"]["inputs"][0]["datasets"]["earnings_summary"]
    assert len(e["categories"]) == 5, r
    assert e["total_rewards"] == "0"
    assert e["period_label"] == "Since Jan 2026 statement cycle"
    assert all(x["rewards"] == "0" for x in e["categories"])
    assert "effective 4/2/26" in e["categories"][0]["label"]
    assert (
        r["r"]["diagnostics"]["chart_rows_detected"] == 5
        and r["r"]["diagnostics"]["chart_rows_parsed"] == 5
    )
    assert "DO NOT READ" not in r["r"]["html"] and "HIDDEN" not in r["r"]["html"]
    print(
        "PASS nested summary header, display:contents shadow hosts, actual chart markup, all five zero rows"
    )
