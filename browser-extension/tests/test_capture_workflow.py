"""Popup smoke test with mocked Chrome APIs, synthetic displayed content only."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from conftest import module_url as module

root = Path(__file__).resolve().parents[1]
summary = "<h1>Rewards Activity</h1><p>Card ending in 1234</p><section><div><p>Available points</p><p>2400</p></div><div><p>Pending points</p><p>0</p></div></section><section><h2>Your earnings</h2><p>120,000 pts</p><p>Since Jan 2026 statement cycle</p><div><span>Base and bonus</span><span>120,000 pts</span></div></section><section><h2>Your redemptions</h2><p>0 pts</p></section>"
activity = "<h1>Transaction details</h1><p>Card ending in 1234</p><p>All activity</p><p>Posted activity</p><ul><li>XFINITY SAMPLE<div>Nov 23, 2026</div><div>3x earn</div><div>120 pts</div><div>$40.00</div></li></ul><p>You've reached the end of your transaction details</p>"


def test_one_click_capture_and_manual_financial_attribution(rendered_page):
    page = rendered_page
    page.route("http://127.0.0.1:8765/**", lambda route: route.fulfill(body=""))
    page.goto("http://127.0.0.1:8765/popup-test")
    page.set_content(
        (root / "popup/index.html")
        .read_text()
        .replace('<script type="module" src="popup.js"></script>', "")
    )
    page.evaluate(
        """([summary,activity])=>{window.chrome??={};window.data={session:null,local:{},page:'summary'};data.local.cardRegistry=[
     ['Ink Business Preferred','1234','ultimate_rewards','points'],
     ['Ink Business Unlimited',null,'ultimate_rewards','points'],
     ['Sapphire Preferred','2345','ultimate_rewards','points'],
     ['United Explorer','3456','united_mileageplus','miles']
    ].map(([product_name,last_four,reward_program,reward_unit])=>({
     card_id:crypto.randomUUID(), card_identity:{issuer:'chase',product_name,last_four,reward_program,reward_unit},
     nickname:product_name, history:{}
    }));chrome.storage={session:{get:async()=>({session:data.session}),set:async x=>{data.session=structuredClone(x.session)}},local:{get:async k=>({[k]:data.local[k]}),set:async x=>{Object.assign(data.local,structuredClone(x))}},onChanged:{addListener(){}}};chrome.tabs={query:async()=>[{id:1,url:'https://ultimaterewardspoints.chase.com/rewards-activity'}]};chrome.scripting={executeScript:async()=>[{frameId:0,documentId:'testdoc',result:{page_type:data.page==='home'?'rewards_home':data.page==='summary'?'rewards_summary':'transaction_list',available:[],cardHints:[['Card ending in 1234']],html:data.page==='home'?'':data.page==='summary'?summary:activity}}]};}""",
        [summary, activity],
    )
    page.evaluate("async url=>{await import(url)}", module(root / "popup/popup.js"))
    page.locator("#liveCapture").wait_for(state="visible")
    assert "Ink Business Preferred" in page.locator("#opportunities").inner_text()
    assert page.locator("#liveCapture").is_enabled()
    page.locator("#liveCapture").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent.includes('Captured and saved')"
    )
    s = page.evaluate("data.session")
    assert len(s["cards"]) == 1
    cid = s["cards"][0]["card_id"]
    assert s["cards"][0]["account_snapshot"]["pending_rewards"] == "0"
    page.evaluate("data.page='list'")
    page.locator("#captureTab").click()
    page.wait_for_function(
        "document.querySelector('#opportunities').textContent.includes('1 records')"
    )
    assert page.locator("#liveCapture").is_enabled()
    page.locator("#liveCapture").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent.includes('Captured and saved')"
    )
    s = page.evaluate("data.session")
    assert len(s["cards"]) == 1 and s["cards"][0]["card_id"] == cid
    assert s["cards"][0]["activity_capture"]["record_count"] == 1
    page.evaluate(
        """()=>{data.page='financial';const old=chrome.scripting.executeScript;chrome.tabs.query=async()=>[{id:1,url:'https://secure.chase.com/synthetic'}];chrome.scripting.executeScript=async()=>[{frameId:0,documentId:'finance',result:{page_type:'financial_transactions',financial:{header:'Ink Business Preferred',last_four:'1234',record_count:1,loaded_count:null,available_count:null,completeness:'complete_displayed_selection',oldest_date:'2026-11-23',newest_date:'2026-11-23',records:[{transaction_date:'2026-11-23',post_date:null,description:'Comcast',issuer_category:'Bills & utilities',displayed_amount:'40.00',original_amount:'-40.00',kind:'purchase',classification_source:'displayed_fields_inference'}]}}}];data.restore=()=>{chrome.scripting.executeScript=old;chrome.tabs.query=async()=>[{id:1,url:'https://ultimaterewardspoints.chase.com/rewards-activity'}]};}"""
    )
    page.locator("#captureTab").click()
    page.wait_for_function(
        "document.querySelector('#opportunities').textContent.includes('End of account activity')"
    )
    assert page.locator("#liveCapture").is_enabled()
    page.locator("#liveCapture").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent.includes('Captured and saved')"
    )
    s = page.evaluate("data.session")
    assert (
        len(s["cards"]) == 1
        and s["cards"][0]["card_id"] == cid
        and s["cards"][0]["financial_capture"]["record_count"] == 1
    )
    # The same valid financial page can be captured with no card header, but only
    # after explicit selection. There must be no silent auto-assignment.
    page.evaluate(
        """()=>{const prior=chrome.scripting.executeScript;chrome.scripting.executeScript=async(...a)=>{const r=await prior(...a);r[0].result.financial.header='';r[0].result.financial.last_four=null;return r;};}"""
    )
    page.locator("#captureTab").click()
    page.wait_for_function(
        "document.querySelector('#opportunities').textContent.includes('Transactions detected')"
    )
    assert not page.locator("#liveCapture").is_enabled()
    page.locator("#liveTarget0").select_option(cid)
    assert page.locator("#liveCapture").is_enabled()
    page.locator("#liveCapture").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent.includes('Captured and saved')"
    )
    s = page.evaluate("data.session")
    assert len(s["cards"]) == 1 and s["cards"][0]["card_id"] == cid
    print(
        "PASS financial capture with explicit manual card selection, no extra confirmation"
    )
    report = page.evaluate(
        "async u=>{const {report}=await import(u);return report(data.session)}",
        module(root / "export/formats.js"),
    )
    assert len(report["cards"][0]["proposed_matches"]["matched"]) == 1
    assert report["schema_version"] == "1.1"
    Draft202012Validator(
        json.loads((root / "export/session.schema.json").read_text()),
        format_checker=FormatChecker(),
    ).validate(report)
    assert report["cards"][0]["financial_capture"]["records"][0]["post_date"] is None
    page.evaluate("data.restore()")
    page.locator("#reviewTab").click()
    assert "1 of 4 cards complete" in page.locator("#sessionInfo").inner_text()
    assert page.locator("#cardReview article").count() == 4
    assert "5 / 5 complete" in page.locator("#cardReview").inner_text()
    assert len(page.evaluate("data.local.cardRegistry")) == 4
    page.on("dialog", lambda d: d.accept())
    page.locator("#new").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent.includes('New session started')"
    )
    page.locator("#reviewTab").click()
    assert "0 of 4 cards complete" in page.locator("#sessionInfo").inner_text()
    assert "Previous activity" in page.locator("#cardReview").inner_text()
    assert (
        page.evaluate(
            "data.local.cardRegistry.find(x=>x.card_id===data.local.cardRegistry[0].card_id).history.activity_capture.record_count"
        )
        == 1
    )
    # Business name aliases allow an existing unlinked inventory card to be bound once.
    page.evaluate(
        """()=>{data.page='financial';const old=chrome.scripting.executeScript;chrome.tabs.query=async()=>[{id:1,url:'https://secure.chase.com/synthetic'}];chrome.scripting.executeScript=async()=>[{frameId:0,documentId:'business',result:{page_type:'financial_transactions',financial:{header:'Ink Business Unlimited',last_four:'4321',record_count:1,loaded_count:null,available_count:null,completeness:'complete_displayed_selection',oldest_date:'2026-11-23',newest_date:'2026-11-23',records:[{transaction_date:'2026-11-23',post_date:null,description:'Sample Store',issuer_category:'Shopping',displayed_amount:'20.00',original_amount:'-20.00',kind:'purchase',classification_source:'displayed_fields_inference'}]}}}];data.restore=()=>{chrome.scripting.executeScript=old;chrome.tabs.query=async()=>[{id:1,url:'https://ultimaterewardspoints.chase.com/rewards-activity'}]};}"""
    )
    page.locator("#captureTab").click()
    page.wait_for_function(
        "document.querySelector('#opportunities').textContent.includes('Ink Business Unlimited')"
    )
    assert not page.locator("#liveCapture").is_enabled()
    ink_id = page.evaluate(
        "data.local.cardRegistry.find(c=>c.card_identity.product_name==='Ink Business Unlimited').card_id"
    )
    page.locator("#liveTarget0").select_option(ink_id)
    page.locator("#liveCapture").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent.includes('Captured and saved')"
    )
    assert (
        page.evaluate(
            "data.local.cardRegistry.find(c=>c.card_identity.product_name==='Ink Business Unlimited').card_identity.last_four"
        )
        == "4321"
    )
    assert len(page.evaluate("data.local.cardRegistry")) == 4
    page.locator("#captureTab").click()
    page.wait_for_function(
        "document.querySelector('#opportunities').textContent.includes('Recognized')"
    )
    assert page.locator("#liveCapture").is_enabled()
    print("PASS link existing Ink Unlimited entry once, then auto-assign")
    page.evaluate("data.restore()")
    page.evaluate("data.page='home'")
    page.locator("#captureTab").click()
    page.wait_for_function(
        "document.querySelector('#opportunities').textContent.includes('See rewards activity')"
    )
    assert not page.locator("#liveCapture").is_visible()
    print(
        "PASS synthetic saved inventory, auto card mapping, one-click three-screen capture, same card ID, proposed matches, checklist, previous history, homepage excluded"
    )
