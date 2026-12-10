"""Opt-in extension suite. Requires pytest, playwright and a Chromium executable."""

from functools import partial
import base64
import re
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import os
from pathlib import Path
import shutil

import pytest

UNPACKED = os.getenv("CONNECT_UNPACKED") == "1"

EXT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def origin():
    if UNPACKED:
        digest = hashlib.sha256(os.fsencode(EXT)).hexdigest()[:32]
        extension_id = "".join(chr(ord("a") + int(i, 16)) for i in digest)
        yield f"chrome-extension://{extension_id}"
        return
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=EXT)
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture(scope="module")
def launch_browser():
    from playwright.sync_api import sync_playwright

    chromium = (
        os.getenv("CHROMIUM")
        or shutil.which("chromium")
        or shutil.which("google-chrome")
    )
    with sync_playwright() as pw:

        def launch(profile):
            context = pw.chromium.launch_persistent_context(
                profile,
                executable_path=chromium,
                channel="chromium",
                ignore_default_args=["--disable-extensions"],
                args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"]
                if UNPACKED
                else [],
                headless=True,
                viewport={"width": 430, "height": 680},
            )
            if not UNPACKED:
                context.add_init_script("""window.chrome ??= {};
                    const storage = {
                      get: async key => ({[key]: JSON.parse(localStorage.getItem(key))}),
                      set: async fields => {
                        for (const [key, value] of Object.entries(fields)) {
                          localStorage.setItem(key, JSON.stringify(value));
                        }
                      }
                    };
                    chrome.storage = {session: storage, local: storage, onChanged: {addListener() {}}};""")
            return context

        yield launch


@pytest.fixture(scope="module")
def browser_context(tmp_path_factory, launch_browser):
    context = launch_browser(tmp_path_factory.mktemp("connect-profile"))
    try:
        yield context
    finally:
        context.close()


@pytest.fixture
def popup(browser_context, origin):
    page = browser_context.new_page()
    from playwright.sync_api import expect
    page.set_default_timeout(6000)
    page.goto(f"{origin}/popup/index.html")
    expect(page.locator("#sessionInfo")).to_have_text(re.compile(r".+"))
    page.evaluate("chrome.storage.session.set({session:null})")
    page.reload()
    expect(page.locator("#sessionInfo")).to_have_text(re.compile(r".+"))
    yield page
    page.close()


@pytest.fixture
def api(popup):
    paths = ["parsers/chase", "capture/session", "core/validate", "export/formats"]
    popup.evaluate(
        """async paths => {
      const modules = await Promise.all(paths.map(p => import('../' + p + '.js')));
      Object.assign(window, ...modules);
      window.read = async name => (await fetch('../fixtures/' + name + '.html')).text();
      window.sample = async name => parse(await read(name), 'fixture');
      window.save = (s, p, target) => capture(s, p, target ?? p.inputs.map(() => 'new'));
    }""",
        paths,
    )
    return popup.evaluate


@pytest.fixture
def rendered_page(browser_context):
    page = browser_context.new_page()
    page.set_default_timeout(6000)
    try:
        yield page
    finally:
        page.close()


def module_url(path):
    """Load a file-backed JS module in an otherwise detached synthetic page."""

    def replace_import(match):
        dependency = (path.parent / match[2]).resolve()
        return match[1] + module_url(dependency) + match[3]

    source = re.sub(
        r"""(from\s+['"])(\.[^'"]+)(['"])""", replace_import, path.read_text()
    )
    mime = "application/json" if path.suffix == ".json" else "text/javascript"
    return f"data:{mime};base64," + base64.b64encode(source.encode()).decode()
