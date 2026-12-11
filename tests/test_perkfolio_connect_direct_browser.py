"""Run the unpacked staging extension against a loopback-only Flask test ledger."""
from contextlib import contextmanager
from pathlib import Path
import os
import shutil
import subprocess
from threading import Thread

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from test_perkfolio import app, create_card, ledger

HOST = "pwindynasty.pythonanywhere.com"
EXTENSION = Path(__file__).resolve().parents[1] / "browser-extension"


@contextmanager
def staging_browser(app, tmp_path):
    cert, key = tmp_path / "test.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-subj", f"/CN={HOST}", "-days", "1", "-out", str(cert), "-keyout", str(key)],
                   check=True, capture_output=True)
    server = make_server("127.0.0.1", 0, app, threaded=True, ssl_context=(str(cert), str(key)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as driver:
            def launch():
                return driver.chromium.launch_persistent_context(
                    tmp_path / "profile", channel="chromium",
                    executable_path=os.getenv("CHROMIUM") or shutil.which("chromium"),
                    ignore_default_args=["--disable-extensions"],
                    args=[f"--load-extension={EXTENSION}", f"--disable-extensions-except={EXTENSION}",
                          "--no-proxy-server", "--ignore-certificate-errors",
                          f"--host-resolver-rules=MAP {HOST} 127.0.0.1:{server.server_port}, MAP * ~NOTFOUND"])
            yield launch
    finally:
        server.shutdown()
        thread.join()


@pytest.mark.skipif(os.getenv("CONNECT_UNPACKED") != "1", reason="requires an unpacked-extension browser")
def test_connected_capture_restart_retry_and_confirm(app, ledger, tmp_path):
    client, _, hh, _ = ledger
    with staging_browser(app, tmp_path) as launch:
        ctx = launch()
        origin = f"https://{HOST}"
        ctx.add_cookies([dict(name="session", value=client.get_cookie("session").value, url=origin)])
        page = ctx.new_page()
        page.goto(f"{origin}/perkfolio/imports?household={hh}")
        page.get_by_role("button", name="Start Connect session").click()
        expect(page.locator("#connect-status")).to_contain_text("Connected.")
        extension = ctx.service_workers[0].url.split("/connect/")[0]
        popup_url = extension + "/popup/index.html"
        popup = ctx.new_page()
        popup.goto(popup_url)
        expect(popup.locator("#connection")).to_contain_text("Staging · Household")
        popup.get_by_text("Developer / manual inputs", exact=True).click()
        popup.select_option("#sample", "ink-activity")
        popup.locator("#save").click()
        expect(popup.locator("#cardReview")).to_contain_text("No confirmed import checkpoint")
        with ctx.expect_page() as first:
            popup.locator("#send").click()
        first.value.wait_for_url("**/connect/*")
        path = first.value.url
        first.value.close()
        ctx.close()

        ctx = launch()
        # Session cookies expire at browser close. Restore the synthetic owner's login.
        ctx.add_cookies([dict(name="session", value=client.get_cookie("session").value, url=origin)])
        popup = ctx.new_page()
        popup.goto(popup_url)
        popup.locator("#reviewTab").click()
        expect(popup.locator("#count")).to_have_text("1")
        expect(popup.locator("#lastTransfer")).to_contain_text("Awaiting import confirmation")
        popup.locator("#sync").click()
        expect(popup.locator("#status")).to_contain_text("refreshed")
        with ctx.expect_page() as second:
            popup.locator("#send").click()
        preview = second.value
        preview.wait_for_url(path)
        preview.get_by_role("button", name="Confirm import").click()
        expect(preview.locator("#connect-confirmed")).to_be_visible()
        expect(popup.locator("#lastTransfer")).to_contain_text("Last confirmed")
        expect(popup.locator("#cardReview")).to_contain_text("Last confirmed import")
        popup.locator("#disconnect").click()
        expect(popup.locator("#connection")).to_contain_text("Disconnected")
        expect(popup.locator("#count")).to_have_text("0")
        ctx.close()


def test_browser_transport_with_simulated_chrome(app, ledger):
    """Exercise real form/worker/popup code and Flask routes without an extension grant."""
    import mimetypes
    from urllib.parse import urlsplit

    client, _, hh, _ = ledger
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM") or shutil.which("chromium"),
                                     args=["--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"])
        ctx = browser.new_context()
        ctx.add_init_script("""window.chrome ??= {};
            chrome.storage = {
              local: {get:async k=>({[k]:JSON.parse(localStorage.getItem(k))}),
                set:async fields=>Object.entries(fields).forEach(([k,v])=>localStorage.setItem(k,JSON.stringify(v))),
                remove:async k=>localStorage.removeItem(k), setAccessLevel:async()=>{}},
              session: {get:async k=>({[k]:JSON.parse(sessionStorage.getItem(k))}),
                set:async fields=>Object.entries(fields).forEach(([k,v])=>sessionStorage.setItem(k,JSON.stringify(v)))},
              onChanged:{addListener(){}}
            };
            chrome.tabs = {query:async()=>[],create:async({url})=>window.open(url)};
            chrome.runtime = {id:"test",onMessage:{addListener(fn){window.workerMessage=fn}},
              sendMessage:async msg=>{
                await import("/connect/worker.js");
                return new Promise(resolve=>workerMessage(msg,{url:location.href,id:"test",frameId:0},resolve));
              }};
        """)

        offline = False

        def local_only(route):
            url = urlsplit(route.request.url)
            if url.hostname != HOST:
                return route.abort()
            if offline and url.path.endswith("/connect/session"):
                return route.abort()
            if url.path.startswith(("/perkfolio", "/static")):
                req = route.request
                res = client.open(url.path + ("?" + url.query if url.query else ""), method=req.method,
                                  follow_redirects=True, data=req.post_data_buffer, headers={
                                      k: v for k, v in req.headers.items()
                                      if k in ("content-type", "x-csrf-token", "x-connect-generation")})
                headers = dict(res.headers)
                headers.pop("Set-Cookie", None)
                return route.fulfill(status=res.status_code, headers=headers, body=res.data)
            asset = (EXTENSION / url.path.lstrip("/")).resolve()
            if not asset.is_relative_to(EXTENSION) or not asset.is_file():
                return route.abort()
            route.fulfill(path=asset, content_type=mimetypes.guess_type(asset)[0])

        ctx.route("**/*", local_only)
        origin = f"https://{HOST}"
        page = ctx.new_page()
        page.goto(f"{origin}/perkfolio/imports?household={hh}")
        page.add_script_tag(path=EXTENSION / "connect/page.js")
        page.evaluate("document.getElementById('start-connect').click()")
        assert page.evaluate("localStorage.getItem('connectedProfile')") is None
        page.locator("#start-connect").click()
        expect(page.locator("#connect-status")).to_contain_text("Connected.")
        popup = ctx.new_page()
        popup.goto(origin + "/popup/index.html")
        popup.get_by_text("Developer / manual inputs", exact=True).click()
        popup.select_option("#sample", "ink-activity")
        popup.locator("#save").click()
        expect(popup.locator("#cardReview")).to_contain_text("No confirmed import checkpoint")
        offline = True
        popup.locator("#send").click()
        expect(popup.locator("#status")).to_contain_text("Could not reach Perkfolio")
        expect(popup.locator("#count")).to_have_text("1")
        offline = False
        with ctx.expect_page() as draft:
            popup.locator("#send").click()
        draft.value.wait_for_load_state()
        path = draft.value.url
        draft.value.close()
        popup.reload()
        popup.locator("#reviewTab").click()
        expect(popup.locator("#count")).to_have_text("1")
        expect(popup.locator("#lastTransfer")).to_contain_text("Awaiting import confirmation")
        with ctx.expect_page() as retry:
            popup.locator("#send").click()
        preview = retry.value
        preview.wait_for_url(path)
        preview.get_by_role("button", name="Confirm import").click()
        expect(preview.locator("#connect-confirmed")).to_be_visible()
        preview.add_script_tag(path=EXTENSION / "connect/page.js")
        preview.wait_for_function("""() => JSON.parse(localStorage.getItem(
          JSON.parse(localStorage.getItem('connectedProfile')))).confirmed""")
        popup.reload()
        popup.locator("#reviewTab").click()
        expect(popup.locator("#lastTransfer")).to_contain_text("Last confirmed")
        expect(popup.locator("#cardReview")).to_contain_text("Last confirmed import")
        other, _ = create_card(app, client, ledger[1], owner=2, last_four="4567")
        page.goto(f"{origin}/perkfolio/imports?household={other}")
        page.add_script_tag(path=EXTENSION / "connect/page.js")
        page.locator("#start-connect").click()
        expect(page.locator("#connect-status")).to_contain_text("Connected.")
        popup.reload()
        expect(popup.locator("#connection")).to_contain_text("Household 2")
        expect(popup.locator("#count")).to_have_text("0")
        assert popup.evaluate("""async () => {
          const {api} = await import('/connect/state.js');
          try {await api({origin:'https://example.invalid',id:1}, 'directory');return false}
          catch (e) {return e.message.includes('Unknown Perkfolio connection')}
        }""")
        page.goto(f"{origin}/perkfolio/imports?household={hh}")
        page.add_script_tag(path=EXTENSION / "connect/page.js")
        page.locator("#start-connect").click()
        expect(page.locator("#connect-status")).to_contain_text("Connected.")
        assert client.post(f"/perkfolio/households/{hh}", data={
            "action":"reset_activity", "confirmation":"RESET", "csrf_token":ledger[1]}).status_code == 302
        popup.reload()
        popup.locator("#reviewTab").click()
        popup.locator("#send").click()
        expect(popup.locator("#status")).to_contain_text("was reset")
        popup.locator("#sync").click()
        expect(popup.locator("#status")).to_contain_text("refreshed")
        expect(popup.locator("#cardReview")).not_to_contain_text("Last confirmed import")
        expect(popup.locator("#count")).to_have_text("1")
        browser.close()
