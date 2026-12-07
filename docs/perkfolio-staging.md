# Perkfolio Phase 1

Perkfolio is a Flask blueprint at /perkfolio. It uses RosterDash’s Flask-Login session and authorizes each request through its own household memberships. Household members can own cards without having a login. A household administrator grants access to another existing RosterDash username from the Household screen. Set PERKFOLIO_ENABLED=1 in the staging WSGI environment to expose the pages and navigation link.

## Architecture

- The Perkfolio models and the migration use the existing SQLAlchemy extension. Every new table starts with perkfolio_. The catalog separates the Chase card product, its effective-dated versions and earning rules, the reward program, and each household’s card and reward account.
- The Chase importer preserves transaction and post dates, the original signed amount and description, and the issuer’s category and type. It converts negative sales into positive eligible spend. Preview saves normalized rows temporarily. Confirmation commits the ledger and calculations together and clears the preview payload. A file hash detects exact repeats, while a normalized fingerprint and occurrence number preserve selection of legitimate identical rows. Likely overlaps with different post dates appear in the preview for review.
- The reward engine saves a calculation and its component labels, quantities, rates, and rule references. Additive base, category, and other bonus components round to hundredths at the transaction level. MySQL stores fixed-point decimals, and the SQLite implementation uses scaled integers. Append a new effective-dated product version or household override to change future calculations. Use the explicit action within a transaction’s details when a historical calculation needs to be replaced.
- The reconciliation service matches within a card and requires the same merchant, transaction type, and absolute amount. It ranks exact transaction date first, then exact post date, then dates within two calendar days of either. Multiple equally ranked transactions or issuer rows claiming the same transaction go to review. Manual assignment records its author and reason. Incorrect evidence can be withdrawn and corrected.
- Statements group transactions by post date. A close day past month end uses that month’s last day. The service compares the issuer’s total and any supplied base, category, and other buckets with the saved calculations. The default tolerance is 0.01 points and can be set per cycle. A balanced cycle creates statement-level evidence. Individual confirmations require a transaction match. Reward-account transfers and adjustments stay outside purchase earnings and statement calculations.
- Mutations use session CSRF tokens and check household membership. The importer validates the selected last four digits, CSV headers, file size, and field limits. Jinja escapes display text, private pages disable caching, and the application makes no issuer requests. Source uploads are closed during parsing. Screenshots are manually transcribed. The source files, CSV memo, credentials, and full card numbers have no storage fields.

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
python -m pytest -q
python -m flask --app app:create_app run
```

Open /perkfolio, sign in to RosterDash, and create a household and Ink Business Preferred card. The automated tests use synthetic Chase activity and reward evidence in tests/fixtures/perkfolio. To try those files in the app, enter last four digits 1234, an account start on or before July 1, 2026, and a statement closing day of 25. Import chase_activity.csv and paste issuer_evidence.csv into **Enter reward activity**. Expect seven confirmed purchases earning 719.75 points with zero variance and one account transfer.

The optional private test uses the supplied Chase export and a private plaintext transcription of the screenshot. Enter one line per activity item in the same format as issuer_evidence.csv. The columns are ISO date, description, type, absolute amount, points, and optional multiplier. For the transfer, leave the amount and multiplier blank and retain the commas. Keep both files outside the repository.

```bash
PERKFOLIO_VALIDATION_CSV=/path/to/private/chase-activity.csv \
PERKFOLIO_VALIDATION_EVIDENCE=/path/to/private/transcribed-evidence.csv \
python -m pytest -q
```

## PythonAnywhere staging

After the PR is approved and landed on stage through the normal review flow, find the staging source directory, virtualenv, and MySQL database name on the PythonAnywhere Web tab. Use the staging app’s existing configuration in the Bash console. Take a staging database backup before applying schema changes.

```bash
export ROSTERDASH_STAGE_SOURCE='/home/YOUR_ACCOUNT/PATH_TO_STAGE_CHECKOUT'
export ROSTERDASH_STAGE_VENV='/home/YOUR_ACCOUNT/.virtualenvs/STAGE_VIRTUALENV'
export ROSTERDASH_STAGE_DB='YOUR_ACCOUNT$STAGE_DATABASE'

(
  set -eu
  cd "$ROSTERDASH_STAGE_SOURCE"
  test "$(git branch --show-current)" = stage
  git fetch origin stage
  git merge --ff-only origin/stage
  "$ROSTERDASH_STAGE_VENV/bin/python" - <<'PY'
import os
from app import create_app, db
from scripts.migrate_perkfolio import migrate

with create_app().app_context():
    if db.engine.dialect.name != "mysql" or db.engine.url.database != os.environ["ROSTERDASH_STAGE_DB"]:
        raise SystemExit("Configured database differs from the expected staging MySQL database.")
    migrate()
    print("Perkfolio tables and catalog are ready.")
PY
  "$ROSTERDASH_STAGE_VENV/bin/python" -m pytest -q
)
```

Enable PERKFOLIO_ENABLED=1 in the staging WSGI environment, reload the staging web app, and open /perkfolio. The migration can run repeatedly. To roll back the feature, disable the flag and reload. To also remove the Perkfolio schema, first back up its data and keep the feature disabled, then use the staging virtualenv to run python -m scripts.migrate_perkfolio --database "$ROSTERDASH_STAGE_DB" --downgrade. The downgrade deletes all Perkfolio records.

## Manual validation with the private fixture

1. Add the Ink Business Preferred card with the last four digits from the attached activity export and the actual account start and billing days. Confirm the product’s 1× base, +2× phone, internet, and cable, +2× travel, and dated +2× Lyft promotion.
2. Preview the attached Chase CSV and confirm 33 rows, including 20 purchases, 9 payments, 3 returns, and 1 fee. Check the positive eligible spend and the original negative amounts on the sales. Confirm the import and upload the identical file again to verify the count stays at 33.
3. Transcribe the three Comcast and four Lyft purchases from the screenshot. Open each of the seven transaction rows and compare the merchant, transaction date, post date, signed amount, components, and observed points with the sources. Each match should reference the transaction date and have zero variance. Comcast should break down as 1× base and +2× category. Lyft should show 1× base, +2× travel, and +2× promotion.
4. Enter the Combine points activity as a transfer. Check that it appears in reward-account activity and that the sum and variance of the seven matched purchases stay unchanged. The other purchases remain calculated only when there is no issuer or statement evidence.
5. On a test card with a complete cycle, enter a matching statement total and any available buckets. Check that transactions without their own evidence become statement reconciled. Change a bucket beyond the rounding tolerance and check the review queue. Enter an intentionally unmatched evidence line and verify the manual review path.
6. Grant a second RosterDash login access from Household. Confirm it can open the household and its card. From a separate login without a membership, verify direct card, evidence, and mutation URLs return 404.

## Known limitations and Phase 2

The first build supports one Chase export mapping and one catalog product. The validation promotion covers only the supplied evidence dates. Exact issuer promotion dates outside that range, combined category spending caps, full issuer rounding behavior, automatic refund linkage, and missing statement inputs can require manual review. The 1× fallback and issuer-category mappings are estimates. Outside the validation data, statement comparisons use the available ledger and any entered buckets. A matching total cannot prove the source CSV covers the whole cycle.

Next, support longer verified rule windows and issuer caps, more card products including Capital One, additional CSV mappings, and merchant-category history. Build card recommendations on that classification history, then expand to benefits and annual thresholds, compatible reward balances and transfers, and redemption comparisons.
