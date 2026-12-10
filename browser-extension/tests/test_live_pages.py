"""Local rewards DOM in Chromium, with only Chrome's tab/scripting/storage boundaries substituted."""
from contextlib import contextmanager
import json
from urllib.parse import urlsplit

import pytest
from playwright.async_api import CDPSession

from conftest import EXT, UNPACKED
from perkfolio.importers.chase_rewards import parse_rewards_text

BASE = "http://127.0.0.1:8765"
pytestmark = pytest.mark.skipif(UNPACKED, reason="This suite explicitly substitutes toolbar APIs. See the toolbar checklist for native verification.")


def serve_harness(route):
    path = EXT / "harness" / urlsplit(route.request.url).path.rsplit("/", 1)[-1]
    if path.is_file():
        route.fulfill(path=path)
    else:
        route.fulfill(status=404, body="")


class Toolbar:
    def __init__(self, context, origin):
        self.context = context
        self.origin = origin
        self.page = context.new_page()
        self.page.route(f"{BASE}/**", serve_harness)
        # An exposed binding runs on the Playwright event loop. Await its
        # CDP requests to avoid re-entering the synchronous dispatcher.
        self.cdp = CDPSession(context.new_cdp_session(self.page)._impl_obj)
        self.tab_id = 11
        self.calls = []

    def query(self):
        return [{"id": self.tab_id, "url": self.page.url}]

    async def execute(self, request):
        self.calls.append(request["args"][-1])
        assert request["world"] == "ISOLATED" and request["target"]["tabId"] == self.tab_id
        frame = (await self.cdp.send("Page.getFrameTree"))["frameTree"]["frame"]
        doc = frame["loaderId"]
        if request["target"].get("documentIds", [doc]) != [doc]:
            raise ValueError("The original document has been replaced.")
        ctx = await self.cdp.send("Page.createIsolatedWorld", {"frameId": frame["id"], "worldName": "Perkfolio fixture"})
        # Execute the exact function and serializable arguments passed to chrome.scripting.
        value = await self.cdp.send("Runtime.evaluate", {
            "contextId": ctx["executionContextId"], "returnByValue": True,
            "expression": f"({request['func']})(...{json.dumps(request['args'])})",
        })
        if "exceptionDetails" in value:
            raise ValueError(value["exceptionDetails"]["text"])
        return [{"frameId": 0, "documentId": doc, "result": value["result"].get("value")}]

    @contextmanager
    def popup(self):
        page = self.context.new_page()
        page.set_default_timeout(6000)
        page.expose_function("activeTabs", self.query)
        page.expose_function("executeInPage", self.execute)
        page.add_init_script("""chrome.tabs={query: options => {
            if (!options.active || !options.lastFocusedWindow) throw Error("Unexpected target");
            return activeTabs();
          }};
          chrome.scripting={executeScript: request => executeInPage({...request,func:request.func.toString()})};""")
        page.goto(self.origin + "/popup/index.html")
        page.wait_for_function("document.querySelector('#sessionInfo').textContent && document.querySelector('#livePage').textContent && !/^(Checking|Reading)/.test(document.querySelector('#livePage').textContent)")
        try:
            yield page
        finally:
            page.close()


@pytest.fixture
def toolbar(browser_context, origin):
    t = Toolbar(browser_context, origin)
    # Begin each case with an empty synthetic financial session.
    p = browser_context.new_page()
    p.goto(origin + "/popup/index.html")
    p.evaluate("localStorage.clear()")
    p.close()
    yield t
    t.page.close()


def preview(p):
    p.locator("#livePreview").click()
    p.locator("#save:visible").wait_for()


def save(p, index=None):
    if index is not None:
        p.select_option("#target0", index=index)
    p.locator("#save").click()
    p.get_by_text("Capture saved.", exact=True).wait_for()


def stored(p):
    return p.evaluate("async () => (await chrome.storage.session.get('session')).session")


def test_toolbar_capture_session(toolbar, tmp_path):
    t = toolbar
    t.page.goto(BASE + "/home.html")
    with t.popup() as p:
        assert p.locator("#livePage").inner_text() == "Rewards homepage"
        assert t.calls == ["capture"]
        assert p.locator("#liveCapture").is_hidden()
        assert stored(p)["cards"] == []
        p.get_by_text("Developer / manual inputs", exact=True).click()
        p.select_option("#sample", "household-balances")
        p.locator("#save:visible").wait_for()
        save(p)
        ink, sapphire, united = stored(p)["cards"]
        assert ink["card_identity"]["product_name"] == "Ink Business Preferred" and ink["card_identity"]["last_four"] == "1234"
        assert ink["account_snapshot"]["available_rewards"] == "5786"
        assert united["account_snapshot"]["pending_rewards"] == "1946"
    t.page.goto(BASE + "/ink.html")
    with t.popup() as p:
        assert "Earnings" in p.locator("#opportunities").inner_text()
        preview(p)
        save(p)
        ink = stored(p)["cards"][0]
        assert ink["earnings_summary"]["total_rewards"] == "232256"
        assert len(ink["earnings_summary"]["categories"]) == 6
        assert ink["redemption_summary"]["total_rewards"] == "0"
        assert ink["activity_capture"] is None
    for path, card_index, components in [("ink-list.html", 0, 2), ("sapphire.html", 1, 1)]:
        t.page.goto(BASE + "/" + path)
        with t.popup() as p:
            preview(p)
            save(p)
        t.page.locator("[data-open]").click()
        with t.popup() as p:
            assert p.locator("#livePage").inner_text() == "Transaction details"
            preview(p)
            assert p.locator("#target0").input_value() == ""
            p.select_option("#target0", value=stored(p)["cards"][card_index]["card_id"])
            save(p)
            rows = stored(p)["cards"][card_index]["activity_capture"]["records"]
            detail = next(r["detail"] for r in rows if r["detail"])
            assert len(detail["components"]) == components and detail["post_date"]
    t.page.goto(BASE + "/united.html")
    with t.popup() as p:
        assert not p.locator("#liveCapture").is_enabled()
        preview(p)
        assert "manually load more" in p.locator("#contexts").inner_text()
        assert p.locator("#target0").input_value() == ""
        save(p, 1)
        assert stored(p)["cards"][2]["activity_capture"]["record_count"] == 3
    t.page.locator("[data-more]").click()
    with t.popup() as p:
        preview(p)
        assert "15 records" in p.locator("#contexts").inner_text()
        save(p, 1)
    t.page.locator("[data-open]").click()
    with t.popup() as p:
        preview(p)
        save(p, 1)
        with p.expect_download() as download:
            p.locator("#downloadJson").click()
        output = tmp_path / "session.json"
        download.value.save_as(output)
        exported = json.loads(output.read_text())
        from jsonschema import Draft202012Validator
        Draft202012Validator(json.loads((EXT/"export/session.schema.json").read_text())).validate(exported)
        card = exported["cards"][2]
        assert len(exported["cards"]) == 3
        assert "live_card_by_tab" not in exported and BASE not in output.read_text()
        assert card["activity_capture"]["capture_source"] == "live_dom"
        assert card["activity_capture"]["completeness"] == "complete_available_history"
        assert card["validation"]["totals"]["miles"]["purchase_rewards"] == "1946.64"
        assert card["validation"]["enriched_count"] == 1
        p.select_option("#scope", value=card["card_id"])
        with p.expect_download() as download:
            p.locator("#downloadText").click()
        txt=tmp_path/"rewards.txt"
        download.value.save_as(txt)
        assert "Current and pending activity" in card["validation"]["by_activity_group"]
        assert parse_rewards_text(txt.read_text())[0]["posting_status"] == "pending"
        p.once("dialog", lambda d:d.accept())
        p.locator("#clear").click()
        p.get_by_text("Session cleared.", exact=True).wait_for()
        assert stored(p)["cards"] == []


def test_unsupported_routes_and_denied_ui(toolbar):
    t=toolbar
    t.page.goto(BASE+"/unsupported.html")
    with t.popup() as p:
        assert p.locator("#livePage").inner_text() == "No supported rewards information detected on this page."
        assert t.calls == []
        approved = p.evaluate("""async base => {
          const {approvedTitle} = await import('../capture/live.js');
          return [base+'/home.html','https://secure.chase.com/rewards','http://127.0.0.1.evil.test:8765/home.html',
            base+'/home.html#/transfer',base+'/home.html?payment=1','http://user@127.0.0.1:8765/home.html',base+'/login'].map(approvedTitle);
        }""",BASE)
        assert approved == ["Rewards homepage", "Chase financial activity"] + [None]*5
    t.page.goto(BASE+"/ink.html")
    t.page.evaluate("document.querySelector('main').insertAdjacentHTML('afterbegin','<form><input type=password></form>')")
    with t.popup() as p:
        assert p.locator("#livePreview").is_hidden()
        assert t.calls == ["capture"]


@pytest.mark.parametrize("change", ["amount", "card", "tab", "document"])
def test_revalidate_before_save(toolbar, change):
    t=toolbar
    t.page.goto(BASE+"/ink.html")
    with t.popup() as p:
        preview(p)
        if change=="tab":
            t.tab_id += 1
        elif change=="document":
            t.page.reload()
        else:
            if change == "card":
                t.page.locator("article p").first.evaluate("(el) => el.textContent='SAMPLE BUSINESS HOLDER (...9999)'")
            else:
                t.page.locator("article div span").first.evaluate("(el) => el.textContent='9999'")
        p.locator("#save").click()
        p.wait_for_function("document.querySelector('#status').dataset.error === 'true'")
        assert stored(p)["cards"] == []


def test_live_projection_boundaries(toolbar):
    t=toolbar
    t.page.goto(BASE+"/united.html")
    t.page.evaluate("""() => {
      const li=document.querySelector('li');
      li.insertAdjacentHTML('beforeend','<div style="opacity:0"><span>OPAQUE_SECRET</span></div><p hidden>HIDDEN_SECRET</p><input value="INPUT_SECRET"><dl><dt>Membership number</dt><dd>SYNTHETIC_PRIVATE</dd></dl><section aria-label="Unrelated account"><p>OTHER_SECRET</p></section>');
      document.querySelector('main').insertAdjacentHTML('beforeend','<div>OUTSIDE_SECRET</div>');
      window.siteOnlyToken='MAIN_WORLD_SECRET';
    }""")
    with t.popup() as p:
        raw=p.evaluate("""async () => (await (await import('../capture/live.js')).activeRewards('capture')).html""")
        assert 'SAMPLE PHOTO SHOP' in raw
        assert all(x not in raw for x in ("SECRET","SYNTHETIC_PRIVATE","Private checking","UNITED • SAMPLE A","data-open","<script","<input"))
        preview(p)
        save(p, 1)
        assert stored(p)["cards"][0]["activity_capture"]["record_count"] == 3


def test_summary_tables_and_legacy_grouping(api):
    raw = """<h1>Rewards Activity</h1><section><h2>Your earnings</h2>
    <table><tbody><tr><td>Total earnings</td><td>12 points</td></tr>
    <tr><td>Base purchases</td><td>12 points</td></tr></tbody></table></section>"""
    card = api("""async html => {
      const list=await sample('ink-activity'); const old=save(newSession(),list);
      const next=save(old,parse(html),[old.cards[0].card_id]);
      return next.cards[0];
    }""",raw)
    assert card["activity_capture"]["record_count"] == 8
    assert card["earnings_summary"]["categories"][0]["label"] == "Base purchases"


@pytest.mark.parametrize("label,expected", [
    ("Points combined to Sapphire Preferred (…2345)", "2345"),
    ("To account ending in 2345", "2345"),
])
def test_transfer_counterparty_and_partner_description(api, label, expected):
    internal, partner = api("""label => {
      const dlg = markup=>parse('<div role="dialog"><h2>Transaction details</h2>'+markup+'</div>').inputs[0];
      return [dlg('<p>Combine points</p><p>-9,704 pts</p><p>Transaction date</p><p>Nov 27, 2026</p><p>'+label+'</p><p>Status</p><p>Complete</p>'),
        dlg('<p>Transfer points to partners</p><p>-514,000 points</p><p>United MileagePlus Point Transfer</p>')];
    }""", label)
    assert internal["identity"]["last_four"] is None
    assert internal["datasets"]["detail"]["destination_last_four"] == expected
    assert partner["datasets"]["detail"]["partner_program"] == "united_mileageplus"


def test_enabled_issuer_routes_in_isolated_world(toolbar):
    t = toolbar
    source = """<!doctype html><main><h1>Rewards Activity</h1>
    <p>Ink Business Preferred (…1234)</p>
    <div><div><span>5,786</span><span>Available points</span></div><div><span>0</span><span>Pending points</span></div></div>
    <div><h2>Your earnings</h2><p>Since Jan 2026 statement cycle</p><strong>116 points</strong>
    <div><span>Base purchases</span><span>116 points</span></div></div>
    <div><h2>Recent points activity</h2><h3>Posted activity</h3><ul role="list"><li><span>Sample merchant</span><span>Nov 1, 2026</span><span>2 pts</span><span>$1.00</span></li></ul></div>
    <aside>Unrelated household data</aside></main>"""
    # Fulfill every request locally. These are issuer-shaped URLs with synthetic content.
    united=(EXT/"harness/united.html").read_text().replace('<script defer src="demo.js"></script>',"").replace('<link rel="stylesheet" href="demo.css">',"")
    t.page.route("**/*", lambda r: r.fulfill(status=200,content_type="text/html; charset=utf-8",
        body=united if r.request.url.startswith("https://chaseloyalty.chase.com/") else source))
    t.page.goto("https://ultimaterewardspoints.chase.com/rewards-activity")
    with t.popup() as p:
        assert p.locator("#livePage").inner_text() == "Rewards Activity summary"
        preview(p)
        assert p.locator("#target0").input_value() == "new"
        save(p)
        card=stored(p)["cards"][0]
        assert card["card_identity"]["last_four"] == "1234"
        assert card["account_snapshot"]["available_rewards"] == "5786"
        assert card["earnings_summary"]["total_rewards"] == "116"
        assert card["activity_capture"] is None
    t.page.goto("https://chaseloyalty.chase.com/rewards-activity")
    with t.popup() as p:
        assert p.locator("#livePreview").is_visible()
        preview(p)
        assert "miles" in p.locator("#contexts").inner_text()
        assert p.locator("#target0").input_value() == ""
        assert "Ink Business Preferred" not in p.locator("#target0").inner_text()
        save(p, 1)
        card=stored(p)["cards"][1]
        assert card["activity_capture"]["record_count"] == 3
        assert card["activity_capture"]["more_available"] and card["card_identity"]["reward_unit"] == "miles"
    for url in ["https://secure.chase.com/web/auth/logon", "https://secure.chase.com/web/auth/dashboard#/dashboard/payments/rewards",
                "https://ultimaterewardspoints.chase.com/transfer/start","https://ultimaterewardspoints.chase.com.evil.test/rewards-activity"]:
        calls=len(t.calls)
        t.page.goto(url)
        with t.popup() as p:
            assert p.locator("#livePreview").is_hidden() and len(t.calls)==calls


def test_nested_title_and_value_before_label(api):
    card = api("""() => {
      const html='<h1>Rewards Activity</h1><div><span>Available points</span></div><div><span>12</span><span>Pending points</span></div><div><div><span>Your earnings</span></div><p>Since Jan 2026 statement cycle</p><b>4 points</b><div><span>Base purchases</span><span>4 points</span></div></div>';
      return report(save(newSession(),parse(html))).cards[0];
    }""")
    assert card["account_snapshot"]["available_rewards"] is None
    assert card["account_snapshot"]["pending_rewards"] == "12"
    assert card["earnings_summary"]["total_rewards"] == "4"
    assert [c["label"] for c in card["earnings_summary"]["categories"]] == ["Base purchases"]


def test_card_panel_excludes_unrelated_values(toolbar):
    t=toolbar
    t.page.goto(BASE+"/ink.html")
    t.page.locator("article").first.evaluate("""el=>el.insertAdjacentHTML('beforeend',
      '<p>Unrelated credit line</p><p>$87,654</p><dl><dt>Membership number</dt><dd><span>AB</span><span>123456</span></dd></dl>')""")
    with t.popup() as p:
        html = p.evaluate("""async ()=>(await (await import('../capture/live.js')).activeRewards('capture')).html""")
        assert "5,786" in html and all(v not in html for v in ["Unrelated","87,654","123456"])


def test_changed_inventory_cannot_redirect_one_click_capture(toolbar):
    toolbar.page.goto(BASE + "/ink.html")
    with toolbar.popup() as p:
        p.locator("#liveCapture").wait_for()
        assert "New card" in p.locator("#opportunities").inner_text()
        p.evaluate("""() => chrome.storage.local.set({ cardRegistry: [{
          card_id: crypto.randomUUID(),
          card_identity: { issuer: 'chase', last_four: '1234',
            reward_program: 'ultimate_rewards', reward_unit: 'points' }
        }] })""")
        p.locator("#liveCapture").click()
        p.get_by_text("Card mapping changed. Refresh detection.", exact=True).wait_for()
        assert stored(p)["cards"] == []
