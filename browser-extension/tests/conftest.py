"""Opt-in extension suite. Requires pytest, playwright and a Chromium executable."""
from functools import partial
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import os
from pathlib import Path
import shutil

import pytest

UNPACKED = os.getenv('CONNECT_UNPACKED') == '1'

EXT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def origin():
    if UNPACKED:
        digest = hashlib.sha256(os.fsencode(EXT)).hexdigest()[:32]
        extension_id = "".join(chr(ord("a") + int(i, 16)) for i in digest)
        yield f"chrome-extension://{extension_id}"
        return
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=EXT))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture(scope="module")
def browser_context(tmp_path_factory):
    from playwright.sync_api import sync_playwright

    chromium = os.getenv("CHROMIUM") or shutil.which("chromium") or shutil.which("google-chrome")
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            tmp_path_factory.mktemp("connect-profile"), executable_path=chromium, channel="chromium",
            ignore_default_args=["--disable-extensions"],
            args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"] if UNPACKED else [],
            headless=True, viewport={"width": 430, "height": 680},
        )
        if not UNPACKED:
            # Only the storage boundary is substituted. The temporary profile is unique per suite.
            context.add_init_script("""window.chrome ??= {};
                chrome.storage = { session: {
                  get: async () => ({session:JSON.parse(localStorage.getItem('session'))}),
                  set: async ({session}) => localStorage.setItem('session',JSON.stringify(session))
                }, onChanged: { addListener() {} } };""")
        yield context
        context.close()


@pytest.fixture
def popup(browser_context, origin):
    page = browser_context.new_page()
    page.goto(f"{origin}/popup/index.html")
    page.wait_for_function("document.querySelector('#sessionInfo').textContent.length > 0")
    page.evaluate("chrome.storage.session.set({session:null})")
    page.reload()
    page.wait_for_function("document.querySelector('#sessionInfo').textContent.length > 0")
    yield page
    page.close()


@pytest.fixture
def api(popup):
    paths = ["parsers/chase", "capture/session", "core/validate", "export/formats"]
    popup.evaluate("""async paths => {
      const modules = await Promise.all(paths.map(p => import('../' + p + '.js')));
      Object.assign(window, ...modules);
      window.read = async name => (await fetch('../fixtures/' + name + '.html')).text();
      window.sample = async name => parse(await read(name), 'fixture');
      window.save = (s, p, target) => capture(s, p, target ?? p.inputs.map(() => 'new'));
    }""", paths)
    return popup.evaluate
