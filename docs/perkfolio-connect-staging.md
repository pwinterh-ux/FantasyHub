# Connect 0.2.0 staging release

The enabled origin is `https://pwindynasty.pythonanywhere.com`. Production has no host grant. Use the same unpacked extension directory when upgrading so Chrome retains the extension ID and browser storage. Export any old standalone capture before reloading. [Installation and capture instructions](../browser-extension/README.md)

## Owner regression commands

Run these commands in Bash on a validation machine, from the reviewed repository checkout. The temporary archive contains only tracked source. It excludes the deployment's ignored config, credentials, database files and extension storage. The application fixtures inject temporary or in-memory SQLite databases. The native browser test redirects the staging hostname to a loopback TLS server and uses synthetic data.

```bash
set -eu
PF_TEST_ROOT=$(mktemp -d)
mkdir "$PF_TEST_ROOT/src"
git archive HEAD | tar -x -C "$PF_TEST_ROOT/src"
cd "$PF_TEST_ROOT/src"
python3 -m venv "$PF_TEST_ROOT/venv"
. "$PF_TEST_ROOT/venv/bin/activate"
python -m pip install -r requirements.txt pytest playwright
python -m playwright install --with-deps chromium
# For an existing compatible Chromium installation, optionally set CHROMIUM
# to its executable path. The unpacked TLS test also uses the openssl CLI.
python -m pytest -q tests                         # full application suite
python -m pytest -q tests/test_perkfolio*.py       # Perkfolio only
python -m pytest -q browser-extension/tests        # extension only
python -m pytest -q tests/test_perkfolio_connect_direct*.py  # connectivity
CONNECT_UNPACKED=1 python -m pytest -q tests/test_perkfolio_connect_direct_browser.py
```

The last command requires a browser profile that permits unpacked extensions. The simulated Chrome transport test exercises the Flask routes, popup and receipt in Chromium, with local routing and synthetic data. The unpacked test also checks Chrome host grants, cookies, worker delivery and a persistent-profile restart. Full application plus extension coverage can be run in one invocation with `python -m pytest -q tests browser-extension/tests`.

## Deploy after review and merge

For a staging database already on PR #60 there is no migration, dependency change, new credential or background job. In the PythonAnywhere Bash console use the source directory shown on the staging Web tab.

```bash
(
  set -eu
  read -r -p 'Staging source directory: ' PF_STAGE_SOURCE
  cd "$PF_STAGE_SOURCE"
  test "$(git branch --show-current)" = stage
  test -z "$(git status --porcelain)"
  git fetch origin stage
  git merge --ff-only origin/stage
  git log -1 --oneline
  test -f /var/www/pwindynasty_pythonanywhere_com_wsgi.py
  touch /var/www/pwindynasty_pythonanywhere_com_wsgi.py
)
```

The final command reloads the staging WSGI app. If the Web tab lists a different WSGI file, use the **Reload** button for the staging hostname. Update the local extension files to the same reviewed revision and select **Reload** in Chrome's extensions page. Accept the new permission for the staging hostname.

## Owner acceptance

- [ ] Choose a disposable staging household, start Connect, and check the displayed environment, card endings, members and stable mappings. Switch households, disconnect, then reconnect. Each household should recover its own inventory and capture. Verify standalone inventory stays separate.
- [ ] Sign in to Chase and manually navigate to financial and rewards pages. Click Capture once per recognized page. Exercise the manual card choice on a page without a reliable identity. Check dates, record counts, the checklist and overlap guidance.
- [ ] Send a partial capture and close the preview. Restart Chrome and reopen the preview with Send. Check the ledger and confirmed checkpoints before confirming. Download JSON and verify the existing manual uploader can preview it.
- [ ] Confirm once. Compare the receipt, per-dataset import dates, verified intervals and gaps against the extension. A dataset with rejected rows retains its previous checkpoint. Repeat Send on the same capture and verify the receipt and ledger counts.
- [ ] Change the overlap, expire the staging login, and retry after signing in. Keep the popup capture through a network failure. Use **Sync cards** after edits. Reset activity only on the disposable household, verify a stale submission is refused, then sync and check the initial-capture guidance.
- [ ] Verify staging behavior on PythonAnywhere and authenticated Chase, including an unpacked extension upgrade and a new capture after confirmation. Run the owner regression commands and check the [remaining issuer and matching backlog](../browser-extension/docs/backlog.md).
