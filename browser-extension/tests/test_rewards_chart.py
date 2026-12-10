"""Synthetic United chart with rendered open-shadow rows and zero values."""

from pathlib import Path

root = Path(__file__).resolve().parents[1]
from conftest import module_url as module


def test_open_shadow_chart_retains_zero_rewards(rendered_page):
    page = rendered_page
    page.set_content(
        """<main><h1>Rewards Activity</h1><div><span>United Explorer Card (...3456)</span><div><span>780</span><span>Available miles</span></div><div><span>2,141</span><span>Pending miles</span></div></div><div><h2>Your earnings</h2><p>0 miles</p><p>Since Jan 2026 statement cycle</p><div><mds-chart></mds-chart></div></div><div><h2>Your redemptions</h2><p>0 miles</p><div><span>Pay Yourself Back</span><span>0 miles</span></div></div><div><h2>Transaction details</h2><mds-list></mds-list></div></main>"""
    )
    page.evaluate(
        """()=>{let chart=document.querySelector('mds-chart').attachShadow({mode:'open'});chart.innerHTML='<mds-data-table-for-chart></mds-data-table-for-chart>';chart.querySelector('mds-data-table-for-chart').attachShadow({mode:'open'}).innerHTML='<table><tbody>'+['+2 additional miles per dollar on United purchases (effective 4/2/26, year-to-date earnings at prior earn rate included)','+1 additional mile per dollar at hotels','+1 additional mile per dollar at restaurants','1 mile per dollar on all purchases','Other miles earned year to date'].map(t=>'<tr class="data-table-for-chart__row" data-values="DO NOT READ"><th scope="row"><div class="data-table-for-chart__row-value--text"><span>'+t+'</span></div></th><td><span>0 miles</span></td></tr>').join('')+'<tr hidden class="data-table-for-chart__row"><th scope="row">HIDDEN CATEGORY</th><td>900 miles</td></tr></tbody></table>';document.querySelector('mds-list').attachShadow({mode:'open'}).innerHTML='<div class="list__header">Current &amp; pending activity</div><ul><li>NOT A CATEGORY</li></ul>';}"""
    )

    def run():
        return page.evaluate(
            """async ([l,p])=>{const {readRenderedRewards}=await import(l);const {parse}=await import(p);const r=readRenderedRewards(location.href,'Chase rewards','capture');return {r,p:r?.html?parse(r.html,'live_dom'):null}}""",
            [module(root / "capture/live.js"), module(root / "parsers/chase.js")],
        )

    r = run()
    d = r["p"]["inputs"][0]["datasets"]
    e = d["earnings_summary"]
    assert e["total_rewards"] == "0", r
    assert len(e["categories"]) == 5, r
    assert all(x["rewards"] == "0" for x in e["categories"])
    assert "effective 4/2/26" in e["categories"][0]["label"]
    assert e["period_label"] == "Since Jan 2026 statement cycle"
    assert d["account_snapshot"]["pending_rewards"] == "2141"
    assert d["redemption_summary"]["total_rewards"] == "0"
    assert "activity_capture" not in d
    assert (
        "HIDDEN CATEGORY" not in r["r"]["html"] and "DO NOT READ" not in r["r"]["html"]
    )
    print(
        "PASS United nested shadow chart: five zero categories, long label, period, balances, redemption summary, hidden exclusion"
    )
