"""Synthetic United MDS open-shadow list: no authenticated site access."""

from pathlib import Path

root = Path(__file__).resolve().parents[1]
from conftest import module_url as module


def test_open_shadow_posted_and_current_rewards(rendered_page):
    page = rendered_page
    page.set_content(
        """<h1>Transaction details</h1><main><div>Filter by</div><mds-select></mds-select><mds-list id="pending-activity-list"></mds-list><mds-list id="posted-activity-list"></mds-list><p>You've reached the end of your transaction details</p></main>"""
    )
    page.evaluate(
        """()=>{document.querySelector('mds-select').attachShadow({mode:'open'}).innerHTML='<button>All activity</button><div hidden>Purchases</div>';for(const [id,group,rows] of [['pending-activity-list','Current & pending activity',[['SAMPLE INSURANCE COMPANY','Dec 9, 2026','1x earn','410.25 miles','$410.25'],['SAMPLE DENTAL','Dec 8, 2026','1x earn','230 miles','$230.00'],...Array.from({length:12},(_,i)=>['UNITED 016000000'+String(i).padStart(4,'0'),'Nov 30, 2026','3x earn','16.80 miles','$5.60'])]],['posted-activity-list','Posted activity',[['SAMPLE STORE','Nov 29, 2026','1x earn','100 miles','$100.00']]]]){document.getElementById(id).attachShadow({mode:'open'}).innerHTML='<div class="list__container"><div class="list__header">'+group+'</div><ul>'+rows.map(r=>'<li><span class="accessible-text" style="position:absolute;clip:rect(0,0,0,0)">TRUNCATED MERCHANT, Dec 9, 20261x earn, 410.25 miles, $410.25</span><div class="list-item__text-container" aria-hidden="true">'+r.map(t=>'<div>'+t+'</div>').join('')+'<span hidden>NOT DISPLAYED</span></div><a aria-label="Show more transaction details">›</a></li>').join('')+'</ul></div>';}}"""
    )

    def run():
        return page.evaluate(
            """async ([l,p])=>{const {readRenderedRewards}=await import(l);const {parse}=await import(p);const r=readRenderedRewards(location.href,'Chase rewards','capture');return {r,p:r?.html?parse(r.html,'live_dom'):null}}""",
            [module(root / "capture/live.js"), module(root / "parsers/chase.js")],
        )

    r = run()
    assert r["p"], r
    i = r["p"]["inputs"][0]
    a = i["datasets"]["activity_capture"]
    assert a["record_count"] == 15, a
    assert a["records"][0]["description"] == "SAMPLE INSURANCE COMPANY"
    assert i["identity"]["reward_program"] == "united_mileageplus"
    assert i["identity"]["last_four"] is None
    assert a["records"][-1]["activity_group"] == "Posted activity"
    assert a["completeness"] == "complete_available_history"
    assert "TRUNCATED" not in r["r"]["html"] and "NOT DISPLAYED" not in r["r"]["html"]
    assert len([x for x in a["records"] if x["amount"] == "5.60"]) == 12
    page.evaluate(
        "document.querySelector('mds-select').shadowRoot.querySelector('button').textContent='Purchases'"
    )
    assert (
        run()["p"]["inputs"][0]["datasets"]["activity_capture"]["completeness"]
        == "filtered_history"
    )
    page.evaluate(
        "document.querySelector('mds-list').shadowRoot.querySelector('li .list-item__text-container').remove()"
    )
    assert run()["r"]["issue"]
    print(
        "PASS rendered shadow list, 15 rows incl 12 similar, visible merchant, group/filter/completeness, unknown identity, hidden exclusion, fail on unreadable row"
    )
