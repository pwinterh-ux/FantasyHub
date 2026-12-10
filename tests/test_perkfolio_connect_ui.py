"""Exercise Connect's household workflow with the responsive shell and real forms."""
import json
import shutil
from threading import Thread

import pytest
from werkzeug.serving import make_server

from test_perkfolio import app, ledger
from test_perkfolio_connect import paired_capture


@pytest.mark.parametrize("width", [390, 1280])
def test_connect_review_match_and_reset_in_browser(app, ledger, width):
    playwright = pytest.importorskip("playwright.sync_api")
    client, _, household, card = ledger
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        with playwright.sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=shutil.which("chromium"))
            context = browser.new_context(viewport={"width": width, "height": 850})
            context.add_cookies([dict(name="session", value=client.get_cookie("session").value, url=origin)])
            page = context.new_page()
            def fits():
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.goto(f"{origin}/perkfolio/imports?household={household}")
            assert page.get_by_role("button", name="Preview JSON import").is_visible()
            fits()
            data = paired_capture(["Corner Market", "Corner Market"], ["Corner Market"])
            page.locator('input[type=file]').set_input_files(dict(
                name="synthetic.json", mimeType="application/json", buffer=json.dumps(data).encode()))
            page.get_by_role("button", name="Preview JSON import").click()
            page.get_by_text("New activity (3)", exact=True).click()
            assert page.locator("details[open]").get_by_text("Corner Market", exact=False).count() == 3
            fits()
            page.get_by_role("button", name="Confirm import").click()
            assert page.get_by_role("heading", name="Import confirmed").is_visible()
            fits()
            receipt = page.get_by_text("View JSON receipt").get_attribute("href")
            assert page.request.get(page.url.split("?")[0] + receipt).json()["cards"][0]["counts"]["financial_new"] == 2
            page.get_by_role("link", name="Review rewards").click()
            page.get_by_role("link", name="Corner Market", exact=True).first.click()
            assert page.get_by_text("Nearby transactions").is_visible()
            page.get_by_role("radio").first.check()
            fits()
            page.get_by_role("button", name="Confirm match").click()
            page.goto(f"{origin}/perkfolio/households/{household}")
            page.get_by_text("Reset household activity", exact=True).first.click()
            page.get_by_label("Type RESET to confirm").fill("RESET")
            fits()
            page.get_by_role("button", name="Reset household activity").click()
            assert page.get_by_text("Household activity cleared.").is_visible()
            browser.close()
    finally:
        server.shutdown()
        thread.join()
