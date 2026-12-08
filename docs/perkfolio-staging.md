# Perkfolio Phase 1.1

Perkfolio is a Flask blueprint at /perkfolio. It uses RosterDash’s Flask-Login session and authorizes each request through its own household memberships. Household members can own cards without having a login. A household administrator grants access to another existing RosterDash username from the Household screen. Set PERKFOLIO_ENABLED=1 in the staging WSGI environment to expose the pages and navigation link.

## Architecture

- The Perkfolio models and the migration use the existing SQLAlchemy extension. Every new table starts with perkfolio_. The catalog separates the Chase card product, its effective-dated versions and earning rules, the reward program, and each household’s card and reward account.
- The Chase importer preserves transaction and post dates, the original signed amount and description, and the issuer’s category and type. It converts negative sales into positive eligible spend. Preview saves normalized rows temporarily. Confirmation commits the ledger and calculations together and clears the preview payload. A file hash detects exact repeats, while a normalized fingerprint and occurrence number preserve selection of legitimate identical rows. Likely overlaps with different post dates appear in the preview for review.
- The reward engine saves a calculation and its component labels, quantities, rates, and rule references. Additive base, category, and other bonus components round to hundredths at the transaction level. MySQL stores fixed-point decimals, and the SQLite implementation uses scaled integers. Append a new effective-dated product version or household override to change future calculations. Use the explicit action within a transaction’s details when a historical calculation needs to be replaced.
- Rewards preview and confirmation use the same reconciliation service. It requires the same card, normalized merchant, transaction type, and absolute amount. It ranks exact transaction date first, then exact post date, then the nearest date within two calendar days of either. Multiple equally ranked transactions or issuer rows claiming the same transaction go to review. Reported points and multiplier are compared with the saved calculation after matching. Points differences beyond the configured tolerance also go to review. Manual assignment records its author and reason. Incorrect entries can be withdrawn and corrected.
- Statements group transactions by post date. A close day past month end uses that month’s last day. The service compares the issuer’s total and any supplied base, category, and other buckets with the saved calculations. The default tolerance is 0.01 points and can be set per cycle. A balanced cycle creates statement-level evidence. Individual confirmations require a transaction match. Reward-account transfers and adjustments stay outside purchase earnings and statement calculations.
- Mutations use session CSRF tokens and check household membership. The CSV importer validates the selected last four digits, headers, file size, and field limits. Jinja escapes display text, private pages disable caching, and the application makes no issuer requests. Rewards preview reads the ledger and returns signed, normalized fields in the confirmation form. The preview expires after 15 minutes and is bound to the user and card. Confirmation revalidates the fields and uses the current ledger under the card write lock. The original Chase paste is discarded after parsing, and the preview payload stays out of the session cookie.

## Import Chase rewards activity

1. On **Activity**, select the household card, choose **Import CSV**, then preview and confirm the Chase transaction export.
2. Open **Match rewards** for that card. Copy the text of the posted entries from Chase Rewards Activity, paste it into **Paste rewards activity from Chase**, and choose **Preview matches**.
3. Check the detected types, amounts, reported rates, and points. Review the proposed transactions, dates, expected points, and variance. Choose **Import and match rewards** to save the entries. The ledger is checked again at confirmation.
4. Check the added, duplicate, matched, unmatched, and account-activity counts. **Reward matches** shows the saved comparisons. Use **Needs review** for unresolved matches and differences. **Combine points** appears as account activity and is excluded from earnings and variance.

**Activity** defaults to **Rewards activity — purchases and refunds**. Use **Transaction type** and **Status** to narrow the list. The summary always covers eligible purchases and refunds for the selected card. The **Advanced** sections on **Match rewards** still accept comma-separated reward activity and statement-level reconciliation.

## Local run and tests

Install the existing requirements into a virtual environment and install pytest there. For a new local checkout, create an ignored config.py with the following settings. Use your existing local config if it already points to a development database.

```python
import os

SECRET_KEY = os.environ["ROSTERDASH_LOCAL_SECRET"]
SQLALCHEMY_DATABASE_URI = "sqlite:///rosterdash-local.sqlite"
```

The initialization block creates only the RosterDash tables in the new local database. Existing environments already have those tables.

```bash
python -m pip install -r requirements.txt pytest
export ROSTERDASH_LOCAL_SECRET="$(python -c 'from secrets import token_hex; print(token_hex(32))')"
export PERKFOLIO_ENABLED=1
python - <<'PY'
from app import create_app, db
from perkfolio.models import TABLES

with create_app().app_context():
    db.metadata.create_all(bind=db.engine, tables=[table for table in db.metadata.sorted_tables if table not in TABLES])
PY
python -m scripts.migrate_perkfolio --database "$PWD/instance/rosterdash-local.sqlite"
python -m pytest tests/test_perkfolio.py -q
python -m pytest -q
python -m flask --app app:create_app run
```

Open `/perkfolio`, sign in to RosterDash, and create a household and Ink Business Preferred card. The browser checklist below uses the same fixtures as the automated tests.

The optional legacy private test expects a Chase export and structured evidence in the format of `issuer_evidence.csv`. The columns are ISO date, description, type, absolute amount, points, and optional multiplier. For a transfer, leave the amount and multiplier blank and retain the commas. Keep private files outside the repository.

```bash
PERKFOLIO_VALIDATION_CSV=/path/to/private/chase-activity.csv \
PERKFOLIO_VALIDATION_EVIDENCE=/path/to/private/transcribed-evidence.csv \
python -m pytest -q
```

## PythonAnywhere staging

**Phase 1.1 requires no schema migration.** It uses the Perkfolio tables already provisioned for PR #49. After review and merge to `stage`, find the staging source directory and virtualenv on the PythonAnywhere Web tab. Use the existing staging configuration in the Bash console.

```bash
export ROSTERDASH_STAGE_SOURCE='/home/YOUR_ACCOUNT/PATH_TO_STAGE_CHECKOUT'
export ROSTERDASH_STAGE_VENV='/home/YOUR_ACCOUNT/.virtualenvs/STAGE_VIRTUALENV'

(
  set -eu
  cd "$ROSTERDASH_STAGE_SOURCE"
  test "$(git branch --show-current)" = stage
  git fetch origin stage
  git merge --ff-only origin/stage
  "$ROSTERDASH_STAGE_VENV/bin/python" -m pytest tests/test_perkfolio.py -q
  "$ROSTERDASH_STAGE_VENV/bin/python" -m pytest -q
)
```

Reload the staging web app and open `/perkfolio` with a staging test account. Run the checklist below. To roll back Phase 1.1, revert the Phase 1.1 changes through a PR to `stage`, fast-forward the staging checkout, and reload the staging web app. Phase 1.1 evidence uses the existing schema and remains readable after the revert.

## Manual browser validation

Use the synthetic transaction fixtures in `tests/fixtures/perkfolio`.

1. Create a test household and an Ink Business Preferred card ending in 1234. Use an account start on or before July 1, 2026, and a statement closing day of 25. Preview and import `chase_rewards_transactions.csv`.
2. Paste `chase_rewards.txt` and select **Preview matches**. Expect eight entries, seven proposed matches with zero variance, and a **Combine points** transfer of −4,852 points. The $79.92 Lyft purchase matches on post date. Open **Match rewards** in another tab to check that the preview has saved nothing.
3. Confirm the preview. Expect eight added, seven matched, zero unmatched, and one account activity. In **Activity**, check that expected and observed rewards are each 3,551.35 points and matched variance is 0.00. Expand a Comcast and a Lyft row to verify the saved 3× and 5× calculations and their components.
4. Repeat the paste. All eight entries should preview as duplicates. Confirm and verify that zero entries are added. Paste a purchase with an unknown merchant on the test card to check **No transaction found** and the **Needs review** link after confirmation. Paste a block with a missing points line and verify the error names the entry.
5. On a fresh test card, import `chase_activity.csv`. The default view shows 20 purchases and three refunds. Check **Payments** for nine rows, **Fees** for one, and **All activity** for 33. Check that the totals stay the same and the payment and fee rows show dashes in the reward columns. On a ledger with more than 40 rows of one type and status, go to page 2 and verify that both filters persist. Apply either filter and check that the list returns to page 1.
6. On the fresh test card, use **Advanced · Enter structured reward activity** to paste `issuer_evidence.csv`. Expect seven matches totaling 719.75 points and a transfer. Use **Advanced · Statement reconciliation** to compare a cycle’s saved total and any available buckets. A balanced statement marks unmatched eligible transactions as statement reconciled. Change a value beyond the tolerance to verify review behavior.
7. Grant a second RosterDash login access from **Household** and verify it can preview its card. From a separate login without membership, verify that direct card and evidence URLs return 404.

## Known limitations and Phase 2

The Chase text parser supports English month-name dates with four-digit years, a description and points line per entry, and optional earn rates and US dollar amounts. It recognizes **Combine points** and explicitly labeled points or rewards adjustments as account activity. Other entries need a dollar amount. For unsupported layouts, localized numbers or dates, screenshots, or account events with unfamiliar labels, use the advanced structured form. Each paste is limited to 100 entries and 32,000 characters.

The catalog supports one Chase export mapping and one card product. The validation promotion covers only the supplied evidence dates. Exact issuer promotion dates outside that range, combined category spending caps, full issuer rounding behavior, automatic refund linkage, and missing statement inputs can require manual review. The 1× fallback and issuer-category mappings are estimates. Statement comparisons use the available ledger and submitted buckets, so a balanced total alone cannot establish whether the CSV covers the whole cycle.

Next, support longer verified rule windows and issuer caps, more card products including Capital One, additional CSV mappings, and merchant-category history. Build card recommendations on that classification history, then expand to benefits and annual thresholds, compatible reward balances and transfers, and redemption comparisons.

Perkfolio should eventually have its own application shell in place of the inherited RosterDash `base.html` layout. Continue using RosterDash authentication.
